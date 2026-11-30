"""In-app notifications plus emails, written to the outbox in the same
transaction as the change that caused them (the "transactional outbox"
pattern): if the change rolls back, no email is ever sent."""

from ..repositories import EmailRepository, NotificationRepository, UserRepository


def deliverable(address):
    return bool(address) and not address.endswith("@invalid")


class Notifier:
    def __init__(self, conn, base_url=""):
        self.conn = conn
        self.base_url = (base_url or "").rstrip("/")
        self.notifications = NotificationRepository(conn)
        self.emails = EmailRepository(conn)
        self.users = UserRepository(conn)

    def url(self, path):
        return f"{self.base_url}{path}" if path else ""

    def notify(self, user_id, subject, body, link=None, email=True):
        """Show a notification in the person's account and (optionally) email it."""
        user = self.users.get(user_id)
        if user is None or user["anonymised_at"]:
            return
        if not user["is_guest"]:
            self.notifications.add(user_id, subject, body, link)
        if email and deliverable(user["email"]):
            text = f"Hello {user['full_name']},\n\n{body}\n"
            if link:
                text += f"\n{self.url(link)}\n"
            text += "\nCampus Resource Booking - Learning Resources team\n"
            self.emails.queue(user["email"], subject, text)

    def email(self, address, subject, body):
        """An email to an address that may not belong to an account (codes)."""
        if deliverable(address):
            self.emails.queue(address, subject,
                              body + "\n\nCampus Resource Booking - Learning Resources team\n")
