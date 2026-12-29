# Sautikit and Vapi incoming-call integration

## Architecture and current limitations

The existing application is Django 5 with Django REST Framework. Customer phone
numbers live on `users.User`; laundry orders live on `orders.Order`. The existing
`GET /orders/phone-number/` endpoint is not used by this integration: call context
is assembled directly from those models, and only the limited fields needed by
the receptionist are returned. The existing phone lookup endpoint remains
authentication-protected; opening it to anonymous phone-number searches could
expose customer/order data.

`IncomingCallSession` stores one Sautikit session per call. The Sautikit event
endpoint checks a long, secret URL path and persists the inbound event without
doing external work, so it can return promptly. It does not trust the unsigned
event as proof of identity. Before returning any customer context, the protected
Vapi endpoint fetches `GET /v1/calls/{sessionId}` from Sautikit and checks the
session ID, inbound direction, active status, caller number, and called number.
Customer and order lookup then runs against the Wild Wash database.

No Celery task configuration was found in the project. This implementation
therefore defers provider verification and customer lookup until Vapi requests
the context; it does not add an unconfigured queue or pretend that a background
job is running.

**Automatic call-to-session correlation is not yet enabled.** Sautikit's
published event and call-record schemas identify a Sautikit session, while
Vapi's SIP documentation describes inbound SIP headers as assistant variables.
The reviewed Sautikit routing documentation does not promise that it forwards a
custom SIP header containing its session ID. The code deliberately does not join
calls using the latest event, caller number plus timestamp, or an unverified
Vapi call ID. Until Sautikit confirms and forwards a per-call session header,
the receptionist must use the fallback prompt below and must not call the
context endpoint with a guessed ID.

The Vapi API Request integration returns context when the assistant calls it;
it does not personalize the initial greeting before that request. A Vapi
`assistant-request` handler or live call-control message would need verified
per-call correlation and assistant configuration before it could safely do so.

## Database

`IncomingCallSession` is in the existing `orders` app. It stores the Sautikit
session ID, the reported and normalized Kenyan caller number, the called
numbers, direction/state, timestamps, optional customer/order relations, the
optional Vapi call ID, verification status, and context expiration. The session
ID is unique, so repeated Sautikit events update the same record.

Only Kenyan national `07…` and `01…` numbers and corresponding `254…` E.164
forms are normalized. Withheld, malformed, and non-Kenyan numbers are not used
for an order lookup. Customer addresses, prices, payment data, and order item
details are not returned in the voice context.

## Endpoints

### Sautikit event

`POST https://api.wildwash.co.ke/webhooks/sautikit/events/<SAUTIKIT_WEBHOOK_SECRET>/`

Configure Sautikit's number `events_url` to this full URL. Sautikit call events
are unsigned, so the endpoint uses a high-entropy secret in the path. Generate a
new random secret for each environment and rotate it if the URL is exposed.
Because secrets in paths can appear in access logs, configure proxy/application
logs to redact this route if possible.

Example inbound event:

```json
{
  "callSessionState": "Ringing",
  "direction": "Inbound",
  "sessionId": "HD_24d73b4518bc",
  "callerNumber": "+254718693484",
  "clientDialedNumber": "+254709094711",
  "destinationNumber": "+254709094711",
  "callStartTime": "2026-06-27+10:00:00",
  "isActive": "1"
}
```

Successful persistence returns `202`:

```json
{"accepted": true, "duplicate": false}
```

A repeated session returns `duplicate: true`. Outbound calls are ignored with
`200`; malformed inbound events return `400`; a wrong URL secret returns `404`.
The endpoint records withheld/invalid caller numbers but never attempts a
customer lookup for them.

### Vapi customer context

`POST https://api.wildwash.co.ke/voice/incoming-customer-context/`

Requires `Authorization: Bearer <VAPI_SERVER_SECRET>`. Vapi should send the
credential through a reusable Vapi Custom Credential, not in the assistant
prompt, request schema, or an unprotected plain-text tool header.

Request:

```json
{
  "sautikit_session_id": "HD_24d73b4518bc",
  "vapi_call_id": "optional-vapi-call-id"
}
```

The Vapi call ID is recorded for diagnostics only; it is **not** used to infer
which Sautikit call it belongs to.

Successful response:

```json
{
  "success": true,
  "customer_found": true,
  "customer": {"name": "John Mwangi"},
  "order_count": 1,
  "orders": [
    {
      "reference": "WW-102-ABC-123",
      "service": "Laundry",
      "status": "In Progress",
      "expected_completion": "2026-12-30T10:00:00+00:00"
    }
  ],
  "lookup_status": "complete",
  "correlation_id": null
}
```

An unrecognized customer returns `200`, `success: true`, `customer_found: false`,
and an empty `orders` array. Relevant active orders are all included; up to
three delivered/cancelled orders updated in the last 60 days may also be
included. A provider outage or database error returns `503` and never masquerades
as an unknown customer. Other responses include `401` for missing/invalid Vapi
credentials, `404` for an unknown session (JSON error code
`call_session_not_found`), `410` for expired/ended calls,
`422` for a withheld/invalid caller number, and `403` when Sautikit verification
does not match the stored event. If the session ID is absent, the endpoint
returns a safe `200` response with `lookup_status: "correlation_required"` and
instructs the assistant to ask for a registered phone number or order reference.

## Environment variables

Copy the integration settings from `.env.example` into the backend environment.
Do not commit real values.

| Variable | Required for | Notes |
| --- | --- | --- |
| `SAUTIKIT_API_BASE_URL` | Call verification | Defaults to `https://api.sautikit.com`; must use HTTPS. |
| `SAUTIKIT_API_TOKEN` | Call verification | Sautikit bearer API key with permission to read calls. |
| `SAUTIKIT_WEBHOOK_SECRET` | Event endpoint | Long, random path secret configured in Sautikit's `events_url`. |
| `SAUTIKIT_WILDWASH_NUMBER` | Call verification | Expected Wild Wash E.164 inbound number; defaults to `+254709094711`. |
| `VAPI_SERVER_SECRET` | Vapi context endpoint | Set the same secret in Vapi's reusable Bearer Token credential. |
| `WILDWASH_CALL_CONTEXT_TTL` | Context expiration | Positive lifetime in seconds; defaults to `900`. |

## Sautikit setup

1. Mint a Sautikit API key with call-read access. Store it as
   `SAUTIKIT_API_TOKEN`; the backend uses the documented bearer authorization
   for `GET /v1/calls/{sessionId}`.
2. Generate a URL-safe high-entropy `SAUTIKIT_WEBHOOK_SECRET` (for example,
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`) and deploy it
   to the API. Set `SAUTIKIT_WILDWASH_NUMBER` if the inbound Wild Wash number
   differs from its default.
3. In the Sautikit dashboard, configure the telephone number's `events_url` as
   `https://api.wildwash.co.ke/webhooks/sautikit/events/<secret>/`.
4. If updating routing through `PUT /v1/numbers/{id}/routing`, send only
   `events_url` so existing forwarding/agent settings are left unchanged.
5. Ask Sautikit support to confirm both original caller-ID preservation and
   whether the SIP INVITE forwarded to Vapi can include a unique header such as
   `X-Sautikit-Session-Id: HD_…`. The published routing/event documentation
   reviewed for this integration does not confirm custom-header forwarding.
6. If Sautikit confirms support, place a test call and inspect the Vapi call
   logs/dynamic variables to prove the exact session ID arrived. Do not enable
   automatic identification until it matches the Sautikit call record.

The Sautikit public API documentation describes `GET /v1/calls/{id}` as
accepting the `HD_…` session ID and returning `session_id`, `direction`,
`remote_e164`, `local_e164`, `status`, and `ended_at`. The implementation checks
those fields against the webhook record before exposing any Wild Wash data.

## Vapi API Request Tool configuration

Create a reusable **Bearer Token** Custom Credential in Vapi:

- Header: `Authorization`
- Include the `Bearer` prefix.
- Token: the deployed `VAPI_SERVER_SECRET`.

Create an API Request Tool with this configuration (select the reusable
credential in the Dashboard; do not paste its token into this JSON):

```json
{
  "type": "apiRequest",
  "name": "get_incoming_customer_context",
  "description": "Retrieve Wild Wash order context only for this call's verified Sautikit session. Never invent or guess the session ID.",
  "method": "POST",
  "url": "https://api.wildwash.co.ke/voice/incoming-customer-context/",
  "credentialId": "<VAPI_CUSTOM_CREDENTIAL_ID>",
  "body": {
    "type": "object",
    "properties": {
      "sautikit_session_id": {
        "type": "string",
        "description": "The trusted call-level Sautikit session ID, injected by a SIP header."
      }
    },
    "additionalProperties": false
  },
  "parameters": [
    {
      "key": "sautikit_session_id",
      "value": "{{sautikit_session_id}}"
    }
  ]
}
```

Vapi documents SIP headers with an `x-` prefix as dynamic assistant variables
(for example, `x-first_name` supplies `first_name`). If and only if Sautikit
confirms that it forwards `X-Sautikit-Session-Id`, configure/test the matching
Vapi variable and static body parameter. If the variable is missing, empty, or
does not match the active Sautikit call, do not call the endpoint with a
model-generated value. Attach the published API Request Tool to the Wild Wash
assistant and verify it through a real inbound call.

## Assistant prompt section

Add these instructions to the Wild Wash assistant:

> Use `get_incoming_customer_context` only when this call has a trusted,
> non-empty `sautikit_session_id` supplied by the SIP integration. Never guess,
> ask the caller for, or substitute a session ID. If the session is missing,
> expired, unverified, or the request fails, do not claim to have found an
> account; politely ask for the registered phone number or order reference and
> offer customer-care escalation.
>
> Use only the returned customer's name, order references, service names,
> statuses, and completion estimates. Never invent an order, status, date, or
> identity. A customer may have several orders; keep them separate. Do not
> disclose addresses, payments, or unrelated personal details. Before discussing
> a particular order, ask the caller to provide its order reference and confirm
> the name on the order; compare those with the retrieved context. If they do
> not match, do not reveal the order status and transfer/escalate to human
> customer care. If no estimate is returned, say that no completion estimate is
> currently available.

The backend does not currently implement a phone-number-only Vapi lookup. This
avoids allowing a model-generated number to retrieve another person's orders.
If there is no verified session header, the assistant must use the safe fallback
and human escalation rather than probing the public order lookup endpoint.

## Deployment and testing

Deploy code and install the model migration before setting the Sautikit events
URL or attaching the Vapi tool:

```powershell
python manage.py migrate
python manage.py test orders.test_voice_integration
python manage.py purge_expired_call_sessions
```

Schedule `purge_expired_call_sessions` to run regularly (for example, every five
minutes) using the host's existing scheduler. This removes expired caller
numbers, customer relations, and temporary order links; expiration is enforced
by the context endpoint even if cleanup has not run yet.

The focused tests cover number normalization, event persistence and duplicate
delivery, outbound and malformed events, Vapi authentication, expiration,
provider verification, multiple orders, unknown callers, withheld caller IDs,
simultaneous calls, and provider/database failures.

## Manual verification

1. Confirm production is using HTTPS and that the migration is applied.
2. Configure all five environment variables, restart the backend, and verify
   that the secrets are not present in source control or logs.
3. Set Sautikit's `events_url` to the secret path. Call the Wild Wash number
   from a Kenyan mobile phone and confirm one `IncomingCallSession` is created
   with the expected `HD_…` ID and E.164/local number.
4. In the Sautikit call record, verify `direction=inbound`,
   `remote_e164` equals the test phone, `local_e164` equals the Wild Wash number,
   and the call is not ended.
5. Inspect the Vapi call logs. Confirm original caller ID and the exact
   `X-Sautikit-Session-Id` dynamic variable are present. If not, stop automatic
   lookup and keep the fallback behavior.
6. With that call's actual session ID, test the protected context endpoint
   using the Vapi credential. Confirm the returned reference/status belongs to
   that caller's order, with no address or payment details.
7. Place two calls from two test customers close together. Confirm each Vapi
   context request carries its own session ID and receives only its own orders.
8. Test unknown, withheld, expired, and mismatched caller cases; confirm none
   receives another customer's order details and provider failures are reported
   as unavailable rather than "customer not found."
9. Only after these checks, enable the Vapi API Request Tool on the production
   assistant. Do not change production telephony routing from this code change.

## Troubleshooting and known limitations

- **No event record:** verify the Sautikit Events URL exactly, including the
  secret path and final slash, and confirm the API is reachable over HTTPS.
- **`401` from the context endpoint:** ensure Vapi's reusable bearer credential
  matches `VAPI_SERVER_SECRET`.
- **`503 provider_unavailable`:** check the Sautikit API token, call-read scope,
  API reachability, and provider timeout. This is not a "customer not found"
  result.
- **`403 Call could not be verified`:** compare the event and Sautikit call
  record's session ID, direction, remote caller, and local destination.
- **`404` or `410`:** confirm the assistant supplied the session ID for this
  current call and that its context has not expired.
- A JSON `404` with `error: "call_session_not_found"` means the route ran but
  there is no persisted session with that ID. A generic Django 404 page means
  the deployed release/proxy is not serving the route shown in this codebase.
- **No session variable in Vapi:** the backend cannot securely associate the
  Sautikit event with that Vapi call. Ask Sautikit about original caller-ID and
  custom SIP-header forwarding; until confirmed, ask for an order reference and
  escalate rather than guessing.
- Sautikit and Vapi account/dashboard configuration must be performed by an
  authorized account owner. This implementation does not change live routing,
  create provider credentials, or claim that a real call was tested.

## Provider references checked

- [Sautikit call.started webhook](https://sautikit.com/developers/webhooks/call-started)
- [Sautikit webhooks](https://sautikit.com/developers/webhooks)
- [Sautikit get call API](https://sautikit.com/developers/api/getCall)
- [Sautikit number routing API](https://sautikit.com/developers/api/updateNumberRouting)
- [Vapi SIP](https://docs.vapi.ai/advanced/sip)
- [Vapi server events](https://docs.vapi.ai/server-url/events.md)
- [Vapi API Request configuration](https://docs.vapi.ai/tools/api-request/configuration.md)
- [Vapi server authentication](https://docs.vapi.ai/server-url/server-authentication.md)
