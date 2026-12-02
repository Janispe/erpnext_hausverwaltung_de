"""Retain unsettled guided dunning queues and their per-address evidence."""

import frappe
from frappe import _
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now

from hausverwaltung.hausverwaltung.doctype.hv_dunning_dispatch.hv_dunning_dispatch import load_dispatch


DUNNING_DISPATCH_ACTIVE = 1
DUNNING_DISPATCH_CANCELLED = 2


def _has_current_dunning_recipients(queue):
    from hausverwaltung.hausverwaltung.page.mahnung_workflow.mahnung_workflow import _customer_email_recipients

    if queue.reference_doctype != "Dunning":
        return False
    dunning = frappe.db.get_value("Dunning", queue.reference_name, ["customer", "docstatus"], as_dict=True)
    if not dunning or dunning.docstatus != 1:
        return False

    dispatch = load_dispatch(queue.reference_name)
    if (
        dispatch.get("email_queue") != queue.name
        or dispatch.get("communication") != queue.communication
        or set(dispatch.get("recipients", [])) != {row.recipient for row in queue.recipients}
    ):
        return False

    # The scheduler's batch SELECT may already have established a MariaDB snapshot.
    # Locking reads also on the contract and contact rows see committed changes.
    allowed, _issue = _customer_email_recipients(dunning.customer, for_update=True)
    return all(row.status == "Sent" or row.recipient in allowed for row in queue.recipients)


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
        if not _has_current_dunning_recipients(current):
            current.update_status("Error", error=_("Die offenen Empfänger passen nicht mehr zum Mietvertrag."))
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
