from django.core.management.base import BaseCommand
from django_celery_beat.models import IntervalSchedule, PeriodicTask
import json

class Command(BaseCommand):
    help = "Setup 5-minute retry jobs"

    def handle(self, *args, **kwargs):
        # Create/Get interval (every 5 minutes)
        schedule, _ = IntervalSchedule.objects.get_or_create(
            every=5,
            period=IntervalSchedule.MINUTES,
        )

        # The three tasks we want to run
        tasks_to_schedule = [
            "orders.tasks.retry_unsent_orders_notifications",
            "orders.tasks.retry_unsent_payment_notifications",
            "payments.tasks.reconcile_pending_payments",
        ]

        for task_path in tasks_to_schedule:
            # Create a separate PeriodicTask for each one
            task, created = PeriodicTask.objects.get_or_create(
                name=f"scheduled_{task_path.split('.')[-1]}",
                defaults={
                    "interval": schedule,
                    "task": task_path,
                    "args": json.dumps([]),
                    "enabled": True,
                },
            )

            if not created:
                task.interval = schedule
                task.enabled = True
                task.save()

        self.stdout.write(self.style.SUCCESS("All 3 retry jobs scheduled independently every 5 mins"))