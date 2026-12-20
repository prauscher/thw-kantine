import re
import os
from difflib import SequenceMatcher
from enum import Enum
from email.header import decode_header
from email.parser import BytesParser
from imaplib import IMAP4_SSL

import requests
from django.core.management.base import BaseCommand
from django.db import transaction

from strichliste.models import Account, Transaction
from login_hermine.utils import send_hermine_channel


class ImapFolderEnum(Enum):
    SEEN = "SEEN"
    DONE = "DONE"


class Command(BaseCommand):
    help = "Überprüfe PayPal-Mails für StriLi-Buchungen"

    def add_arguments(self, parser):
        parser.add_argument("--imap-host", default=os.environ.get("STRILI_IMAP_HOST", ""),
                            help="IMAP-Server für Mailabruf (env: STRILI_IMAP_HOST)")
        parser.add_argument("--imap-auth", default=os.environ.get("STRILI_IMAP_AUTH", ""),
                            help="Zugangsdaten zu --imap-host als username:password "
                                 "(env: STRILI_IMAP_AUTH)")
        parser.add_argument("--hermine-channel",
                            default=os.environ.get("STRILI_HERMINE_CHANNEL", ""),
                            help="Hermine-Channel (env: STRILI_HERMINE_CHANNEL)")

    def send_hermine(self, message: str) -> None:
        send_hermine_channel(self.hermine_channel, message)

    def handle(self, *args, imap_host, imap_auth, hermine_channel, **options) -> None:
        imap_user, imap_password = imap_auth.split(":", 1)

        parser = BytesParser()

        with IMAP4_SSL(imap_host) as session:
            session.login(imap_user, imap_password)
            session.select()
            _, data = session.search(None, "ALL")
            nums = data[0].decode("ascii").split()
            for num in nums:
                _, ((_, body), _) = \
                    session.fetch(num, "(RFC822)")
                msg = parser.parsebytes(body)

                target, hermine_message = handle_message(msg)
                send_hermine_channel(hermine_channel, hermine_message)

                session.copy(num, target.value)
                session.store(num, "+FLAGS", "\\Deleted")
            session.expunge()


def handle_message(msg) -> ImapFolderEnum:
    body = get_msg_body(msg)
    subject = _decode_header(msg["Subject"])
    from_addr = _decode_header(msg["From"])

    message_handlers = {
        "Du hast eine Zahlung erhalten": handle_deposit_message,
        "Sie haben eine Zahlung erhalten": handle_deposit_message,
        "Wir haben den gewünschten Betrag auf Ihr Bankkonto überwiesen": handle_bank_deposit_message,
        "Ihre Abbuchung war erfolgreich.": handle_bank_deposit_message,
    }

    if "<service@paypal.de>" in from_addr and subject in message_handlers:
        return message_handlers[subject](body)

    return ImapFolderEnum.SEEN, f'Konnte Nachricht "{subject}" von "{from_addr}" nicht erkennen. Bitte manuell aus "SEEN" bearbeiten!'


def handle_deposit_message(body: str) -> tuple[ImapFolderEnum, str]:
    if not (body_match := re.search(r">(?P<name>[-\w \.]+?) hat (dir|Ihnen) (?P<amount>[0-9]+)[,\.](?P<amount_dec>[0-9]{2}).+?Transaktionscode.*?<span>(?P<code>\w+?)<", body, flags=re.DOTALL)):
        return ImapFolderEnum.SEEN, 'Konnte Mail zu erhaltener Zahlung nicht verarbeiten. Bitte manuell aus "SEEN" bearbeiten!'

    tx_id = body_match.group("code")
    name = body_match.group("name")
    amount = int(body_match.group("amount")) * 100 + int(body_match.group("amount_dec"))

    comment_match = re.search(r">Mitteilung von .+?</td>.*?<td.*?>(.*?)</td>", body, flags=re.DOTALL)
    comment = comment_match.group(1) if comment_match is not None else None

    deposit_str = f'Einzahlung {tx_id} von {name} über {amount/100:.2f} € ({comment or "Ohne Mitteilung"})'

    if not (account := find_account(name)):
        return ImapFolderEnum.SEEN, f'Konnte {deposit_str} nicht erkennen. Bitte manuell aus "SEEN" bearbeiten.'

    deposit_str = f"{deposit_str} (erkannt als {account})"

    transaction_data = {
        "account": account,
        "kind": Transaction.KIND_DEPOSIT,
        "amount": amount,
        "label": f"PayPal-Einzahlung {tx_id}",
        "booked_by_name": "PayPal-Import",
    }

    with transaction.atomic():
        if account.transactions.filter(**transaction_data).exists():
            return ImapFolderEnum.DONE, f'{deposit_str} war schon hinterlegt, ignoriere erneute Mail.'

        Transaction.objects.create(**transaction_data)

    return ImapFolderEnum.DONE, f'{deposit_str} wurde automatisch verbucht'


def handle_bank_deposit_message(body: str) -> tuple[ImapFolderEnum, str]:
    if not (body_match := re.search(r"(Angeforderter Abbuchungsbetrag|Abgebuchter Gesamtbetrag)</span>.*?<span>(?P<amount>[0-9,\.]+),(?P<amount_dec>[0-9]{2})\s*€\s*EUR.*?Bankkonto</span>.*?<span>(?P<account>.*?)</span>", body, flags=re.DOTALL)):
       return ImapFolderEnum.DONE, 'Konnte Mail zu Abbuchung nicht erkennen - sofern eine Abbuchung erwartet wurde ist keine weitere Handlung erforderlich.'

    amount = int(match.group("amount").replace(".", "").replace(",", "")) * 100 + int(match.group("amount_dec"))
    return ImapFolderEnum.DONE, f'Abbuchung auf Bankkonto "{match.group("account")}" über {amount/100:.02f} € erkannt.'


def find_account(name: str) -> Account | None:
    # do not use Account object, which does not support <
    users = [(SequenceMatcher(None, name, account.name).ratio(), account.pk)
             for account in Account.objects.filter(disabled=False)]
    users.sort(reverse=True)

    if users[0][0] > 0.8 or \
       (users[0][0] > 0.5 and users[0][0] * 0.8 > users[1][0]):
        _, account_id = users[0]
        return Account.objects.get(pk=account_id)

    return None


def get_msg_body(msg_part) -> str:
    if msg_part.is_multipart():
        return "".join(get_body(part) for part in msg_part.get_payload())

    return msg_part.get_payload(decode=True).decode(msg_part.get_content_charset())


def _decode_header(header):
    result = ""
    for decoded_bytes, charset in decode_header(header):
        if charset is None:
            result += decoded_bytes
        else:
            result += decoded_bytes.decode(charset)
    return result
