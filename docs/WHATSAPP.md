# WhatsApp for the till

Until now the till could only prepare a message that a person then sent by hand from their own phone. This work lets
the till send them itself, through WhatsApp's official business service (the WhatsApp Business Cloud API from Meta). It
is built to bring money in: customers are reminded of what they owe without anyone having to remember, and every
customer can see what they owe and how to pay.

The calls are in `murzak_pos/api/whatsapp_api.py`, the connection to Meta is in `whatsapp_client.py`, and every rule
(who is reminded, how often, what a message says, what counts as a real message from WhatsApp) is in
`whatsapp_rules.py`, which has no database and is tested on its own.

## What it does

| Feature | When it happens | Who can switch it on |
| --- | --- | --- |
| **Receipt** | After a sale to a named customer (never to "Walk-in Customer", never for a refund) | Settings > WhatsApp |
| **Payment reminder** | Every day from the business's chosen hour, to a customer whose credit sale is overdue | Settings > WhatsApp |
| **Order update** | When an online-store order is placed and each time its status changes | Settings > WhatsApp |
| **Automatic answers** | A customer texts **BALANCE**, **STOP**, **START** or **HELP** to the shop's number | Settings > WhatsApp |
| **Send now** buttons | A manager sends one receipt or one reminder straight away | Till |

Every feature is **off until the business turns it on**, and each is a separate switch.

What it does not do: it does not read free-form customer messages (those are recorded in the message list for a person to
read), it does not take orders by chat, and it does not send advertising. WhatsApp's rules for business messages are
strict, and a business whose customers report its messages can lose its number.

## What you need before you start

1. A **Meta (Facebook) Business account**, verified if Meta asks.
2. A **WhatsApp Business Platform** app in the [Meta developer dashboard](https://developers.facebook.com).
3. A **phone number** for the business that is not already registered on an ordinary WhatsApp or WhatsApp Business app
   (a number can only live in one place). A new line is the safest choice.
4. A **payment method** on the Meta account. Meta charges for messages a business starts; its price list changes, so
   read the current one before you switch on reminders for many customers.

The till's own address must be reachable from the internet over HTTPS (the same requirement M-Pesa has). Set
`payment_callback_base_url` in `site_config.json` if the site sits behind a proxy; the webhook address uses it.

## Set-up, one step at a time

### 1. Collect four things from Meta

In the developer dashboard, open your app, then **WhatsApp > API Setup**:

| What | Where it is | Notes |
| --- | --- | --- |
| **Phone number ID** | API Setup, under the "From" number | Digits only. This is **not** the phone number itself. |
| **WhatsApp Business Account ID** | API Setup, just above it | Digits only. Optional, kept for reference. |
| **Access token** | A temporary one is shown on that page, but it expires in a day. Make a permanent one: **Business Settings > Users > System users > Add**, give it the app, tick `whatsapp_business_messaging` and `whatsapp_business_management`, then **Generate token** with "never expires". | Treat it like a password. |
| **App secret** | **App settings > Basic > App secret > Show** | Used to prove that messages arriving at the till really came from WhatsApp. Required. |

### 2. Enter them in the till

Open **Settings > WhatsApp** (an owner or an Accounts Manager can). Enter the phone number ID, the access token and the
app secret, and press **Save**. The token and secret are never shown again once saved; a saved one appears as `***`.

Press **Test connection**. A green result shows the verified business name and number. Enter your own phone number to also
receive WhatsApp's standard "hello_world" message.

### 3. Tell Meta where to send replies (the webhook)

Meta reports each message's progress (sent, delivered, read, failed) and the customers' replies to an address. In the
till's WhatsApp settings you will see a **Webhook address** and a **Verify token**. In Meta: **WhatsApp > Configuration >
Webhook > Edit**, paste both, press **Verify and save**, then **Manage** and subscribe to the **messages** field.

Each business has its own address (it carries that business's own key), so one till site can serve many businesses, each
with its own WhatsApp number. Meta checks the address with the verify token, and every report after that is checked with
the app secret; a report with a missing or wrong signature is refused.

### 4. Register the three message templates

WhatsApp only lets a business start a conversation with a message it has **pre-approved**. Create three templates under
**WhatsApp > Message Templates**: category **Utility**, language **English** (or the language in the till's settings).
Use the names and wording below exactly; `{{1}}`, `{{2}}` are filled in by the till, in this order. Add the footer to each
so every customer is told how to stop the messages.

**`murzak_receipt`**

> Hello {{1}}, thank you for shopping at {{2}}. Receipt {{3}} for {{4}}. Balance still to pay: {{5}}.

Values: customer name, shop name, receipt number, total, balance still to pay.

**`murzak_payment_reminder`**

> Hello {{1}}, this is a friendly reminder from {{2}}. You have an unpaid balance of {{3}} ({{4}}). {{5}}

Values: customer name, shop name, amount owed, how late it is (for example "9 days overdue"), how to pay (for example
"Pay by M-Pesa Paybill 123456, account Amina.").

**`murzak_order_update`**

> Hello {{1}}, your order {{2}} from {{3}} is now {{4}}. {{5}}

Values: customer name, order number, shop name, order status, tracking link or note.

Footer for all three: `Reply STOP to stop these messages.`

Meta usually approves a utility template within minutes to a day. If you choose different names, enter them under
**Approved message templates** in the till's settings (lower case letters, digits and underscores only). A template that
is rejected or missing makes every message of that kind fail with a clear reason in the message list.

### 5. Switch features on, one at a time

Start with **Remind customers of overdue balances** and press **Who would be reminded?** first. It lists exactly who the
next run would message, and who it would leave out and why (no number, asked to stop, below the minimum, already reminded
recently, reached the limit). Nothing is sent by looking.

Then set the schedule, fill in **How customers pay** if you want your own wording (otherwise the M-Pesa Paybill or Till
from the payment settings is used), and switch **WhatsApp on**.

## The reminder schedule

Reminders go out once a day, from the hour the business chooses (default 9 in the morning, Kenya time) until 8 in the
evening, so nobody is messaged at night. A server that was down at nine still sends at noon, never at eleven at night. A customer counts as overdue by the same rule as the "Money owed" tile on Home: the invoice's due
date if the customer has payment terms, otherwise 14 days after the sale.

| Setting | Default | Meaning |
| --- | --- | --- |
| First reminder after | 1 day | Days past the due date before the first reminder |
| Then every | 7 days | Days between reminders |
| At most | 3 | Reminders in one stretch of owing; then the customer is left alone |
| Do not remind below | 0 | Skip trivial amounts |

A customer who pays in full and later owes again starts a new count. The message gives the **total** the customer owes
and how late their oldest overdue sale is.

## How it avoids mistakes

* **Never twice.** Every message is first recorded under a unique key (business, kind, subject and stage). Only the process
  that recorded it sends it, so a retry, a double tap or two workers at once cannot send the same message twice.
* **STOP is always honoured.** A customer who texts STOP is never messaged again until they text START. This is
  recorded even if the business has switched WhatsApp or automatic answers off at that moment.
* **A failure is handled by its kind.** A number that is not on WhatsApp is not tried again. A busy WhatsApp or a lost
  connection is tried again on the next run. A bad or expired access token pauses that business for six hours and writes
  one entry to the error log, rather than failing every hour.
* **One receipt per sale.** The sales invoice the system makes at shift close from the day's till sales is not a sale, so it
  gets no receipt; the customer already had theirs.
* **A fault never stops a sale.** Receipts and order updates are queued to run in the background after the sale or order is
  saved, and any error is logged and swallowed.
* **Forged reports are refused.** The webhook accepts a report only when its signature matches the business's app secret
  (HMAC-SHA256 of the raw body), and only for the phone number ID the business saved. A business that has not saved an app
  secret cannot receive reports at all.
* **One business, one set of customers.** Every query is limited to the signed-in or addressed business, and a failure in
  one business never stops the next.

## What customers can text

| They text | The till answers |
| --- | --- |
| `BALANCE` (also `BAL`, `STATEMENT`) | What they owe the shop and how to pay. A number that matches no customer is told so, and is shown nothing. |
| `STOP` (also `UNSUBSCRIBE`, `OPT OUT`) | Confirms, and never messages them again. |
| `START` | Confirms, and messages resume. |
| `HELP` | Tells them the keywords. |
| Anything else | Recorded in the message list for a person to read. No automatic answer. |

A customer is matched by the number WhatsApp reports, which WhatsApp has verified, against the mobile number saved on the
customer. A keyword only counts when it is the whole message ("please stop calling" is not STOP).

## Calls

| Call | Who | What it does |
| --- | --- | --- |
| `get_whatsapp_settings(company)` | Owner, Accounts Manager | The settings, the webhook address, the verify token and the template wording. Secrets come back as `***`. |
| `save_whatsapp_settings(settings, company)` | Owner, Accounts Manager | Saves them. A secret sent as `***` or empty is left as it was. |
| `test_whatsapp(company, phone_number)` | Owner, Accounts Manager | Reads the connected number's details; with a number, sends WhatsApp's `hello_world`. |
| `preview_reminders(company)` | Sales, accounts managers and owners | Who the next run would remind, and who is left out and why. Sends nothing. |
| `send_reminder(customer, company)` | Sales, accounts managers and owners | Reminds one customer now of everything they owe. |
| `send_receipt(doctype, name)` | Anyone who may read the sale | Sends one sale's receipt now. A second press within the same minute does nothing. |
| `list_whatsapp_messages(company, limit, kind, status)` | Sales, accounts managers and owners | Recent messages, newest first, including customers' replies. |
| `whatsapp_webhook?t=<key>` | Meta (no sign-in) | Meta's address check (GET) and its reports (POST). Rate limited and signature checked. |

Hourly, `run_hourly` sends the day's reminders. Daily, `purge_old_messages` removes messages older than a year.

## When a message fails

The message list shows the reason in plain words. The usual ones:

| What you see | Meaning | What to do |
| --- | --- | --- |
| Number is not on WhatsApp (131026) | The customer's saved number has no WhatsApp | Correct the number on the customer. Not tried again. |
| Template does not exist / values do not match (132000, 132001) | The template is missing, not approved in that language, or has a different number of values | Check the name, language and wording against step 4. |
| Message not delivered because the customer has not replied recently (131047) | A plain text was refused outside the 24 hour window | Only answers to a customer's own message are plain text. If you see this on a reminder, the template is not being used; check its name. |
| Access token has expired (190) | The token in the settings is a temporary one | Make a permanent token (step 1). The business is paused for six hours at a time until it works. |
| Recipient is not in the allowed list (131030) | The WhatsApp number is still in test mode | Add the number as a test recipient in Meta, or complete Meta's business verification and go live. |
| Rate limit (130429) | Too many messages too quickly | Tried again on the next run. |

## Privacy

* Phone numbers and message text are kept in **WhatsApp Message Log** for a year, then removed. The sale and the payment
  are the record; the log is a convenience.
* The access token and app secret are stored in Frappe's encrypted password store and are never returned by any call.
* Customers are told how to stop every business-started message, and the till honours it at once.
* The business must have its customers' agreement to be messaged on WhatsApp (for example when they open a credit
  account). Meta's commerce policy and Kenya's Data Protection Act apply to the business, not only to this software.

## Testing

`murzak_pos/api/test_whatsapp_rules.py` and `test_whatsapp_api.py` need no database and no network; every call to WhatsApp
is replaced. They run with the rest of the unit tests (`python .github/scripts/run_unit_tests.py`). The connection to
Meta itself can only be proved against a real account: after set-up, use **Test connection**, then send one receipt and
one reminder to your own number before switching reminders on for customers.
