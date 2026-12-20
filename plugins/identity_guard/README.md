# Identity Guard Plugin

When a contact gets a new phone or reinstalls Signal, their safety number changes. `signal-cli` then blocks messages from and to that contact until the new key is trusted. This plugin makes that visible and lets the superuser fix it from their phone.

## Features

- **Detection:** Checks at startup, when a message can't be received (`UntrustedIdentityException`) and when one can't be sent (`IDENTITY_FAILURE`).
- **Notification:** Sends the superuser the new safety number, once per changed key.
- **Status file:** Writes blocked contacts to `status.json` in the plugin directory. The chat kiosk shows a warning based on it.

New keys are never trusted automatically: a changed safety number can also mean that somebody else has taken over the phone number.

## Command: `trust`

Like all commands, only the superuser may use it unless it is granted to others.

| Command | Effect |
| ------- | ------ |
| `!pot#trust` | Lists blocked contacts and their new safety numbers |
| `!pot#trust,+43123456789` | Accepts the new key |
| `!pot#trust,+43123456789 <safety number>` | Accepts the new key only if it matches, and marks it as verified |

Messages sent while the contact was blocked may be lost and have to be sent again.

If the superuser's own safety number changes, their commands are blocked too. In that case stop pothead and run `signal-cli -a <account> trust -v "<safety number>" <superuser number>` on the machine.
