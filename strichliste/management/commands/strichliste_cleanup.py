from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from strichliste.booking import format_cents
from strichliste.models import Account


class Command(BaseCommand):
    help = "Räume alte Buchungen auf"

    def handle(self, *args, **options) -> None:
        accounts = Account.objects.filter(
            balance=0,
            last_booking_at__lte=timezone.now() - timedelta(days=360),
            username__isnull=True,
        )

        for account in accounts:
            account.delete()
            self.stdout.write(
                f"Lösche Account {account} ({format_cents(account.balance)}, letzte Buchung "
                f"{account.last_booking_at:%Y-%m-%d %H:%M:%S})"
            )
