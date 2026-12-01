"""Retain unsettled guided dunning queues and their per-address evidence."""

import frappe
from frappe import _
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


DUNNING_DISPATCH_ACTIVE = 1
DUNNING_DISPATCH_CANCELLED = 2


class DunningAwareEmailQueue(EmailQueue):
    def send(self, *args, **kwargs):
        if not self.get("hv_dunning_dispatch"):
            return super().send(*args, **kwargs)

        # The scheduler and Dunning cancellation take the same queue row lock.
        # Read both the cancellation marker and recipients under that lock.
        current = frappe.get_doc("Email Queue", self.name, for_update=True)
        if not current.is_to_be_sent():
            return
        if current.hv_dunning_dispatch == DUNNING_DISPATCH_CANCELLED:
            current.update_status("Error", error=_("Die referenzierte Mahnung wurde storniert."))
            return
        return super(DunningAwareEmailQueue, current).send(*args, **kwargs)

    @staticmethod
    def clear_old_logs(days=30):
        cutoff = Now() - Interval(days=days or 31)
        queue = frappe.qb.DocType("Email Queue")
        recipient = frappe.qb.DocType("Email Queue Recipient")
        expired_queue = (
            (queue.creation < cutoff)
            & (queue.hv_dunning_dispatch.isnull() | (queue.hv_dunning_dispatch != DUNNING_DISPATCH_ACTIVE) | (queue.status == "Sent"))
        )
        frappe.qb.from_(queue).delete().where(expired_queue).run()

        # Keep a live queue's recipient evidence even if it becomes Sent
        # between the parent and child deletes.
        live_queues = frappe.qb.from_(queue).select(queue.name)
        frappe.qb.from_(recipient).delete().where(
            (recipient.creation < cutoff) & recipient.parent.notin(live_queues)
        ).run()
