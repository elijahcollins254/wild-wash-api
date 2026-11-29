from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from notifications.models import Notification

from .models import Payment


@receiver(pre_save, sender=Payment)
def capture_previous_payment_status(sender, instance, **kwargs):
    if not instance.pk:
        instance._previous_status = None
        return

    instance._previous_status = (
        sender.objects.filter(pk=instance.pk)
        .values_list('status', flat=True)
        .first()
    )


@receiver(post_save, sender=Payment)
def notify_customer_on_success(sender, instance, created, raw=False, **kwargs):
    if raw or instance.status != Payment.STATUS_SUCCESS:
        return
    if not created and getattr(instance, '_previous_status', None) == Payment.STATUS_SUCCESS:
        return

    order = instance.order if instance.order_id else None
    user = (order.user if order else None) or instance.user
    if user is None:
        return

    message = f"Payment of {instance.currency} {instance.amount:.2f} received"
    if order:
        message += f" for order {order.code}"
    message += "."

    notification = Notification.objects.create(
        user=user,
        order=order,
        message=message,
        notification_type='order_update',
    )

    from notifications.push import queue_notification_push

    queue_notification_push(notification.pk)
