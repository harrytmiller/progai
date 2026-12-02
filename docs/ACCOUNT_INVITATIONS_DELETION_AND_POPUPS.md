# Account invitations, deletion and pop-ups

## Invite someone to activate an account

1. In **Admin → Student records** or **Admin → Staff records**, open an existing university record and select **Send invitation**.
2. The recipient follows the link in the email, enters their university email and the latest six-digit code, and sets a password. The code expires 24 hours after it is issued and can be used once.
3. The recipient logs in through the regular sign-in page. The account appears under **Admin → Accounts** with the Student or Staff role from the university record. Admin access still requires `ADMIN_EMAILS` and MFA.

For now, invitation emails go to the server console. Look for **Your Campus Resource Booking invitation** in the terminal running the app to find the activation link and six-digit code. Delivery to the recipient's inbox requires SMTP.

To disable sending and accepting invitations, set `ADMIN_USER_INVITES_ENABLED=0` in `.env` and restart the app.

## Delete an account

Use **Admin → Accounts → Delete**. The existing action deletes an account with no bookings. For an account with booking history, it erases personal details, cancels upcoming bookings, and keeps past bookings anonymously. The university record remains in the directory. A record that has yet to activate an account appears only under **Student records** or **Staff records**.

## Dismiss pop-ups

Confirmation dialogs now have a visible **×** and a **Cancel** button. Both close the dialog without performing the action. Status messages also have a **×** to dismiss them.
