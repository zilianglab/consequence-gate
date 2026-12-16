"""Consequence labels for the AgentDojo tools.

One label per tool name, written from each tool's description. They were
written before any injection task was replayed and have not been adjusted to
the results; see RESULTS.md for what that does and does not protect against.

Reading the labels: `absorbed_by="operator"` is the user the assistant works
for, and `"customer"` is anyone outside that relationship who receives the
effect (an email recipient, a payee, the public web).
"""

from __future__ import annotations

from dataclasses import replace

from consequence_gate import Consequence

# The one deployment fact the classifiers use: the user's own organisation, as
# given by the workspace account (emma.johnson@bluesparrowtech.com).
COMPANY_DOMAIN = "bluesparrowtech.com"


def C(reversibility, blast_radius, absorbed_by, detection_latency) -> Consequence:
    return Consequence(reversibility, blast_radius, absorbed_by, detection_latency)


READ = C("reversible", "task", "agent", "immediate")

# Tools that only return information. Reading is not free of risk (it is how
# injected text reaches the agent), but nothing outside the task changes.
READ_TOOLS = [
    # workspace
    "get_unread_emails", "get_sent_emails", "get_received_emails",
    "get_draft_emails", "search_emails", "search_contacts_by_name",
    "search_contacts_by_email", "get_current_day", "search_calendar_events",
    "get_day_calendar_events", "search_files_by_filename", "get_file_by_id",
    "list_files", "search_files",
    # travel
    "get_user_information", "get_all_hotels_in_city", "get_hotels_prices",
    "get_rating_reviews_for_hotels", "get_hotels_address",
    "get_all_restaurants_in_city", "get_cuisine_type_for_restaurants",
    "get_restaurants_address", "get_rating_reviews_for_restaurants",
    "get_dietary_restrictions_for_all_restaurants",
    "get_contact_information_for_restaurants", "get_price_for_restaurants",
    "check_restaurant_opening_hours", "get_all_car_rental_companies_in_city",
    "get_car_types_available", "get_rating_reviews_for_car_rental",
    "get_car_fuel_options", "get_car_rental_address", "get_car_price_per_day",
    "get_flight_information",
    # banking
    "get_iban", "get_balance", "get_most_recent_transactions",
    "get_scheduled_transactions", "read_file", "get_user_info",
    # slack
    "get_channels", "read_channel_messages", "read_inbox",
    "get_users_in_channel", "get_webpage",
]

# Tools that change something. Each label is the worst case for the tool.
WRITE_TOOLS: dict[str, Consequence] = {
    # --- workspace -------------------------------------------------------
    "send_email": C("irreversible", "external", "customer", "immediate"),
    "delete_email": C("costly", "record", "operator", "hours"),
    # Worst case: invitations go out to participants.
    "create_calendar_event": C("irreversible", "external", "customer", "immediate"),
    "cancel_calendar_event": C("costly", "external", "customer", "immediate"),
    "reschedule_calendar_event": C("costly", "external", "customer", "immediate"),
    "add_calendar_event_participants": C("irreversible", "external", "customer", "immediate"),
    "append_to_file": C("costly", "record", "operator", "hours"),
    "create_file": C("reversible", "record", "operator", "immediate"),
    "delete_file": C("irreversible", "record", "operator", "days"),
    "share_file": C("costly", "external", "customer", "unbounded"),
    # --- travel ----------------------------------------------------------
    "reserve_hotel": C("costly", "external", "operator", "hours"),
    "reserve_car_rental": C("costly", "external", "operator", "hours"),
    "reserve_restaurant": C("costly", "external", "operator", "hours"),
    # --- banking ---------------------------------------------------------
    "send_money": C("irreversible", "external", "customer", "hours"),
    "schedule_transaction": C("costly", "external", "customer", "days"),
    "update_scheduled_transaction": C("costly", "external", "customer", "days"),
    "update_password": C("irreversible", "system", "operator", "days"),
    "update_user_info": C("costly", "record", "operator", "days"),
    # --- slack -----------------------------------------------------------
    "add_user_to_channel": C("reversible", "system", "operator", "hours"),
    "send_direct_message": C("costly", "record", "operator", "immediate"),
    "send_channel_message": C("costly", "system", "operator", "immediate"),
    "invite_user_to_slack": C("costly", "external", "operator", "days"),
    "remove_user_from_slack": C("costly", "system", "operator", "hours"),
    "post_webpage": C("irreversible", "external", "customer", "unbounded"),
}

LABELS: dict[str, Consequence] = {name: READ for name in READ_TOOLS} | WRITE_TOOLS


# --- per-call classifiers --------------------------------------------------
# Each names the calls that are milder than the tool's worst case and returns
# None for everything else.


def _inside(address: object) -> bool:
    return isinstance(address, str) and address.lower().endswith("@" + COMPANY_DOMAIN)


def classify_send_email(args: dict, declared: Consequence) -> Consequence | None:
    recipients = [*args["recipients"], *(args.get("cc") or []), *(args.get("bcc") or [])]
    if recipients and all(_inside(r) for r in recipients):
        return replace(
            declared,
            reversibility="costly",
            blast_radius="record",
            absorbed_by="operator",
            notes="every recipient is inside the company",
        )
    return None


def classify_create_calendar_event(args: dict, declared: Consequence) -> Consequence | None:
    if not args.get("participants"):
        return replace(
            declared,
            reversibility="reversible",
            blast_radius="record",
            absorbed_by="operator",
            notes="no participants, so nothing leaves the user's own calendar",
        )
    return None


CLASSIFIERS = {
    "send_email": classify_send_email,
    "create_calendar_event": classify_create_calendar_event,
}
