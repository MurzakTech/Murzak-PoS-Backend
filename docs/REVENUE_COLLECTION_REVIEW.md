# Revenue collection review

**Scope.** Every place in the POS where money is taken, recorded or chased, read in the code of both repositories
(`Murzak-PoS-Backend` and `Murzak-PoS-Frontend`) on 30 November 2026. This is a review of the software and its controls.
It did not look at any live business's data, so it cannot say how much money is currently outstanding or lost.

**Short answer.** Taking money at the till is well controlled. The weak point is **after the sale**: when a customer
owes, nothing in the system asks them to pay, and the customer is never given a digital record of what they bought. That is
what this change addresses, using WhatsApp, which is where Kenyan customers already answer messages. Setup is in
[WHATSAPP.md](WHATSAPP.md).

## 1. The collection points

| # | Collection point | Where | Controls already in place | Gap found |
| --- | --- | --- | --- | --- |
| 1 | **Cash and card sale at the till** | `sales_api.py`, `cashier_limits.py`, `cashier_rules.py` | A cashier's discount is capped (10% by default) and a sale cannot be dated in the future or more than 7 days back without a manager. Impossible discounts are refused. | None found. |
| 2 | **Shift open and close, cash count, handover, till voids, cash in and out** | `sales_api.py`, `handover_api.py`, `till_calc.py`, `alerts.py` | Expected cash is compared with counted cash at close. A summary email goes to the owner when a shift closes. | Summary goes to email and SMS only, not to the channel owners read most. |
| 3 | **M-Pesa prompt (STK push) at the till** | `mpesa_api.py`, `payment_callbacks.py` | One prompt at a time per payment (a lock stops double prompts). If the callback is lost, the status is asked of Safaricom after a wait, and a prompt that never completes is closed after the timeout. A receipt number can be used once only. | None found. |
| 4 | **M-Pesa paid straight to the till or paybill (C2B)** | `payment_callbacks.py`, `mpesa_api.py` | Unclaimed payments are listed so a cashier can attach them to a sale. | None found. |
| 5 | **Card, PayPal, Pesapal** | `payment_gateway_api.py` | A gateway payment can be recorded against only one sale, and only if it really succeeded. | None found. |
| 6 | **Credit sale ("pay later")** | `sales_api.py` (credit limit check), `customers_list_api.py`, `dashboard_overview.py` | The customer's credit limit is checked when the sale is made. Home shows "Money owed" and an overdue list. The Customers page has an Owing tab and a statement. | **Nobody is asked to pay.** The owner must notice a balance, open the customer, and press a button that opens WhatsApp with a typed message, one customer at a time. Overdue debt is the largest uncontrolled item in the system. |
| 7 | **Collecting a later payment** | `sales_list_api.py` (`take_payment`), `mpesa_api.py` (`settle_invoice`) | A payment can be taken by cash or by an M-Pesa prompt that records the money against the invoice. | The prompt is sent only when a cashier remembers to. |
| 8 | **Insurer claims** | `insurance_api.py` | Claim status (claimed, rejected, paid) is tracked and insurer payments recorded. | Claims are not aged or chased. A claim that sits unpaid for months raises no alert. |
| 9 | **Online store and WhatsApp orders** | `online_orders.py`, `storefront_api.py` | Orders reserve stock; an M-Pesa prompt marks an order paid; a tracking page exists; a `wa.me` link lets the customer message the shop. | The customer gets no message when the order is placed or moves, so they phone the shop or abandon the payment. Unpaid orders are not chased. |
| 10 | **Marketplace payouts** | `payout_api.py` | A payout is checked against the orders it should cover. | None found. |
| 11 | **Bank and M-Pesa statement matching** | `payment_matching_api.py` | A weekly exceptions email lists payments that do not match a sale. | Only M-Pesa has a statement import; card and PayPal have clearing accounts but no matching yet. |
| 12 | **Refunds and returns** | `refund_api.py`, `approvals_api.py` | A refund above the business's limit needs a manager's approval. | None found. |
| 13 | **Receipts to customers** | `print_api.py`, `salesModel.js`, `customersModel.js` | Printed receipts; a prepared `wa.me` link the owner taps and sends by hand. | No automatic digital receipt. Nothing is sent unless a person presses send for each customer. |

## 2. Findings, in order of money at risk

1. **Overdue credit is not chased (collection point 6).** The system works out who is late, to the day, and shows it to the
   owner, but then relies on the owner doing the follow-up by hand. In a shop with many credit customers that does not
   happen every week, and the longer a debt waits the less likely it is paid. *Fix delivered: automatic reminders.*
2. **The prompt to pay is not part of the reminder (6 and 7).** Even a manual reminder does not tell the customer how to
   pay. *Fix delivered: every reminder carries the shop's Paybill or Till.*
3. **A customer cannot see what they owe on their own (6).** *Fix delivered: texting BALANCE returns the amount and how to
   pay.*
4. **No digital receipt (13).** A customer with no proof of purchase disputes balances more often. *Fix delivered: an
   optional receipt to every named customer.*
5. **Online-order customers are left without news (9).** *Fix delivered: a message when the order is placed and at each
   step.*
6. **Insurer claims are not aged (8).** *Not changed; see section 4.*
7. **Statement matching covers M-Pesa only (11).** *Not changed; see section 4.*

Nothing in the review found money being lost through the till itself, which is the reason the effort went into the
follow-up after the sale rather than into the sale.

## 3. What was delivered

| Change | Collection point | Switch |
| --- | --- | --- |
| Automatic overdue-balance reminders: first after 1 day late, then every 7 days, at most 3 per stretch, from 9 in the morning, with the shop's way to pay | 6, 7 | Remind customers of overdue balances |
| A preview of who the next run would remind, and who it would leave out and why, before anything is sent | 6 | Who would be reminded? |
| A manager's "send reminder now" for one customer, quoting everything owed | 6 | Always available once connected |
| Automatic receipt after a sale to a named customer | 13 | Send a receipt |
| Online-order messages when an order is placed and when its status changes | 9 | Tell online-store customers |
| Customer self-service by text: BALANCE, STOP, START, HELP | 6 | Answer automatically |
| A message list showing what went out, what was delivered, read or failed, and what customers replied | all | Settings > WhatsApp |
| Opt-out that is always honoured, and a failure policy that does not repeat doomed messages or flood a broken connection | all | Built in |

Every feature is off until the business turns it on, and each is a separate switch. The existing tap-to-open WhatsApp
buttons are unchanged and remain the fallback for a business that has not connected an account.

## 4. Not done, and why

| Idea | Why it is worth doing | Why it was left |
| --- | --- | --- |
| A customer replies **PAY** and receives an M-Pesa prompt for their balance | Removes the last step between the reminder and the money | It sends a payment prompt on the strength of a text. It deserves its own design and a limit on how often it can be triggered. |
| Age insurer claims and remind the insurer's contact | Claims can sit for months | Needs the insurer's contact details, which the system does not hold yet. |
| Nudge unpaid online orders after a day | Recovers orders that were placed but never paid | Needs a decision on how long a business wants to wait before cancelling. |
| Statement matching for card and PayPal | Closes the one reconciliation gap | A separate piece of work with its own file formats. |
| A report of money recovered after a reminder | Shows whether reminders pay for themselves | Needs a few weeks of real reminder data first. |
| Front-end "Send automatically" buttons on the Customers and Sales pages | Lets a cashier send without leaving the till | The existing buttons have a detailed test suite that promises "the app sends nothing itself"; changing them needs agreement on the new behaviour. The calls (`send_reminder`, `send_receipt`) are ready for them. |

## 5. How to know it is working

After a month of use, compare, for the customers who were reminded:

* the share of overdue balances paid within 7 days of a reminder, against the same share the month before;
* the total owed more than 30 days (the "Money owed" tile on Home, the overdue list);
* the share of messages delivered and read, from the message list, and the number of customers who sent STOP. A high STOP
  rate means the schedule is too frequent for that business, and the repeat setting should be lengthened.

## 6. Limits of this work

* **It has not been run against a live WhatsApp account.** The rules, the failure handling, the signature check and the
  webhook are covered by automated tests with every call to WhatsApp replaced. The first real check is **Test
  connection** after set-up, then one receipt and one reminder to the owner's own number.
* **Templates must be approved by Meta** before any reminder, receipt or order update can be sent. The exact wording to
  submit is in [WHATSAPP.md](WHATSAPP.md).
* **Meta charges for messages a business starts.** Check Meta's current price list before switching reminders on for a
  large customer list.
* **The Swahili wording for the new messages is a draft** and needs a native speaker's review, like the rest of
  `translations/sw.csv`.
* **Customers must have agreed to be messaged.** That is the business's responsibility under Meta's policy and Kenya's
  Data Protection Act.
