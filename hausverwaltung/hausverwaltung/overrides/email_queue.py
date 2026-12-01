"""Retain unsettled guided dunning queues and their per-address evidence."""

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class DunningAwareEmailQueue(EmailQueue):
    @staticmethod
    def clear_old_logs(days=30):
        cutoff = Now() - Interval(days=days or 31)
        queue = frappe.qb.DocType("Email Queue")
        recipient = frappe.qb.DocType("Email Queue Recipient")
        expired_queue = (
            (queue.creation < cutoff)
            & (queue.hv_dunning_dispatch.isnull() | (queue.hv_dunning_dispatch == 0) | (queue.status == "Sent"))
        )
        frappe.qb.from_(queue).delete().where(expired_queue).run()

        # Keep a live queue's recipient evidence even if it becomes Sent
        # between the parent and child deletes.
        live_queues = frappe.qb.from_(queue).select(queue.name)
        frappe.qb.from_(recipient).delete().where(
            (recipient.creation < cutoff) & recipient.parent.notin(live_queues)
        ).run()
