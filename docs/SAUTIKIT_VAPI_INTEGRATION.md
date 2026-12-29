# Sautikit and Vapi incoming-call integration

## Architecture and current limitations

The existing application is Django 5 with Django REST Framework. Customer phone
numbers live on `users.User`; laundry orders live on `orders.Order`. The existing
`GET /orders/phone-number/` endpoint is not used by this integration: call context
is assembled directly from those models, and only the limited fields needed by
the receptionist are returned. The existing phone lookup endpoint remains
authentication-protected; opening it to anonymous phone-number searches could
expose customer/order data.

`IncomingCallSession` stores the permanent operational record for each Sautikit
call. When an inbound event arrives, Django normalizes the caller number and
resolves a registered customer and relevant orders. A small, expiring context
is cached in Redis when configured; the database remains authoritative for
which calls are active and is the fallback when Redis is unavailable.

Vapi sends no Sautikit or Vapi call ID. The endpoint returns context only when
exactly one unexpired inbound call is active. It returns `404 no_active_call`
for zero calls and `409 ambiguous_active_calls` for more than one; it never
chooses the newest call. Before returning context, Django verifies that
internally selected Sautikit session against Sautikit's call API, including its
active state, caller number, and Wild Wash destination. Provider mismatch fails
closed; a provider outage returns `503` without customer data. Therefore the
first version requires Sautikit/the
telephony provider to allow only one simultaneous inbound call to reach Vapi.
The deployment must also make the call-start event available before Vapi asks
for context; otherwise the safe result is `no_active_call`.

Sautikit events are unsigned. The high-entropy secret in the Events URL is the
webhook authentication mechanism. The backend additionally verifies the
selected session using a Sautikit API credential; Vapi context retrieval has
its own Bearer credential. Rotate the webhook secret if it has appeared in
logs and redact the secret URL path in proxy logs.

## Database

`IncomingCallSession` is in the existing `orders` app. It stores the Sautikit
session ID (also the provider's call reference), reported and normalized caller
number, called number, direction/state, start/end timestamps, customer/order
relations, lookup status, and context expiration. The session ID is unique, so
repeated events update the same record. Ended and expired history is retained;
only the temporary Redis context and index entry are removed.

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
For inbound calls, the endpoint records the unique Sautikit `sessionId`,
normalizes the caller, and stores the customer/order context. A completed or
failed call (`callSessionState: "Completed"` or `isActive: "0"`) ends that
session and removes only its temporary context. An older duplicate start event
cannot reactivate an ended record.

### Vapi customer context

`POST https://api.wildwash.co.ke/voice/incoming-customer-context/`

Requires `Authorization: Bearer <VAPI_SERVER_SECRET>`. Vapi should send the
credential through a reusable Vapi Custom Credential, not in the assistant
prompt, request schema, or an unprotected plain-text tool header.

Vapi needs no call ID or request body:

```json
{}
```

Successful response:

```json
{
  "call_reference": "HD_24d73b4518bc",
  "context_created_at": "2026-12-29T11:02:33+00:00",
  "active_call_status": "Ringing",
  "customer_found": true,
  "customer_name": "John Mwangi",
  "registered_phone_number": "+254718693484",
  "registration_status": "registered",
  "lookup_status": "complete",
  "order_count": 1,
  "orders": [
    {
      "order_reference": "WW-102-ABC-123",
      "service": "Laundry",
      "status": "In Progress",
      "estimated_completion": "2026-12-30T10:00:00+00:00"
    }
  ]
}
```

With zero active calls it returns `404` with `error: "no_active_call"`. With
more than one it returns `409` with `error: "ambiguous_active_calls"` and no
customer data. Exactly one active call returns `200`. A pending or failed
lookup includes no customer or orders and has a non-registered status; an
unknown caller returns `registration_status: "not_registered"` rather than a
fabricated customer. All responses use `Cache-Control: no-store`.
The backend verifies the unique session with Sautikit before returning data;
provider mismatch returns `403 call_verification_failed`, and a provider
verification outage returns `503 call_verification_unavailable`. If the sole
active session changes while provider verification is in flight, the endpoint
returns `409 active_call_changed` without customer data.

The context includes active orders and up to three delivered/cancelled orders
updated in the last 60 days. Customer addresses, prices, payment data, and order
items are not returned.

## Environment variables

Copy the integration settings from `.env.example` into the backend environment.
Do not commit real values.

| Variable | Required for | Notes |
| --- | --- | --- |
| `SAUTIKIT_API_BASE_URL` | Call verification | Defaults to `https://api.sautikit.com`. |
| `SAUTIKIT_API_TOKEN` | Call verification | Sautikit API bearer token with permission to read calls; never log it. |
| `SAUTIKIT_WILDWASH_NUMBER` | Call verification | Expected inbound Wild Wash DID in Kenyan E.164 format. |
| `SAUTIKIT_WEBHOOK_SECRET` | Event endpoint | Long, random path secret configured in Sautikit's `events_url`. |
| `VAPI_SERVER_SECRET` | Vapi context endpoint | Set the same secret in Vapi's reusable Bearer Token credential. |
| `WILDWASH_CALL_CONTEXT_TTL` | Context expiration | Positive lifetime in seconds; defaults to `900`. |
| `VOICE_CONTEXT_REDIS_URL` | Temporary context | Optional; falls back to `REDIS_URL` or `CHANNEL_REDIS_URL`; DB remains authoritative. |

## Sautikit setup

1. Generate a URL-safe high-entropy `SAUTIKIT_WEBHOOK_SECRET` (for example,
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`) and deploy it
   to the API.
2. Configure `SAUTIKIT_API_TOKEN` with a Sautikit API key authorized to read
   calls, and set `SAUTIKIT_WILDWASH_NUMBER` to the inbound DID in E.164 form.
3. In the Sautikit dashboard, configure the telephone number's `events_url` as
   `https://api.wildwash.co.ke/webhooks/sautikit/events/<secret>/`.
4. If updating routing through `PUT /v1/numbers/{id}/routing`, send only
   `events_url` so existing forwarding/agent settings are left unchanged.
5. Configure one simultaneous inbound call/channel for the Wild Wash number.
   If Sautikit does not expose a concurrency limit, enforce it in the upstream
   telephony route by queueing, rejecting, or sending additional callers to
   voicemail. Ensure the call-start Events webhook is sent before forwarding
   the call to Vapi; otherwise Vapi can safely receive `no_active_call`.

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
  "description": "At the beginning of each call, retrieve context for the only active incoming Wild Wash call. Treat registration_status as authoritative; never guess customer or order details.",
  "method": "POST",
  "url": "https://api.wildwash.co.ke/voice/incoming-customer-context/",
  "credentialId": "<VAPI_CUSTOM_CREDENTIAL_ID>",
  "body": {
    "type": "object",
    "properties": {},
    "additionalProperties": false
  }
}
```

Attach the API Request Tool to the Wild Wash assistant and invoke it at the
beginning of each inbound call. No session ID or call ID is sent by Vapi.

## Assistant prompt section

Add these instructions to the Wild Wash assistant:

> At the beginning of every inbound call, call
> `get_incoming_customer_context`. Do not send a guessed session or call ID.
> Treat a customer as identified only when `customer_found` is true and
> `registration_status` is `registered`; a generic HTTP 200 is not proof of
> identity. For `pending`, `lookup_failed`, `not_registered`, `caller_number_unavailable`,
> `no_active_call`, or `ambiguous_active_calls`, do not claim to have identified
> the caller. Ask for the registered phone number or order reference and offer
> customer-care escalation.
>
> Use only the returned customer's name, order references, service names,
> actual statuses, and completion estimates. Never invent an order, status,
> date, or identity. A customer may have several orders; keep them separate. Do not
> disclose addresses, payments, or unrelated personal details. Before discussing
> a particular order, ask the caller to provide its order reference and confirm
> the name on the order; compare those with the retrieved context. If they do
> not match, do not reveal the order status and transfer/escalate to human
> customer care. If no estimate is returned, say that no completion estimate is
> currently available.

Never ask the backend to select the newest call. A 409 means more than one
incoming call is active and no customer's data was returned; ask for identifying
details and escalate rather than retrying with a guessed ID.

## Deployment and testing

Deploy code and apply the model migration after checking the production
migration state, before setting the Sautikit Events URL or attaching the Vapi
tool:

```powershell
python manage.py migrate
python manage.py test orders.test_voice_integration
python manage.py purge_expired_call_sessions
```

Schedule `purge_expired_call_sessions` to run regularly (for example, every five
minutes) using the host's existing scheduler. It marks expired contexts inactive
and removes Redis context entries, but preserves `IncomingCallSession` history.
Expiration is enforced by the endpoint even if cleanup has not run yet.

The focused tests cover normalization, persistence, duplicate and out-of-order
events, end cleanup, TTL expiry, Vapi authentication, pending and unknown
customers, order context, and simultaneous-call rejection.

## Manual verification

1. Confirm production is using HTTPS and that the migration is applied.
2. Configure `SAUTIKIT_WEBHOOK_SECRET`, `VAPI_SERVER_SECRET`,
   `SAUTIKIT_API_TOKEN`, `SAUTIKIT_WILDWASH_NUMBER`,
   `WILDWASH_CALL_CONTEXT_TTL`, and optionally `VOICE_CONTEXT_REDIS_URL`;
   restart the backend and verify
   that the secrets are not present in source control or logs.
3. Set Sautikit's `events_url` to the secret path. Call the Wild Wash number
   from a Kenyan mobile phone and confirm one `IncomingCallSession` is created
   with the expected `HD_…` ID and E.164/local number.
4. Confirm the Vapi endpoint returns only the registered customer's context
   and that no address, payment, or unrelated details are included.
5. Test `no_active_call`, pending lookup, unknown caller, ended call, and TTL
   expiration; ensure the assistant asks for identifying details when context
   is unavailable.
6. During a controlled test, create two active inbound sessions and confirm
   Vapi receives `409 ambiguous_active_calls` with no customer details.
7. Verify Sautikit's configured concurrency limit/queue prevents two calls from
   reaching Vapi simultaneously. Do not enable production routing until this is
   confirmed.

## Troubleshooting and known limitations

- **No event record:** verify the Sautikit Events URL exactly, including the
  secret path and final slash, and confirm the API is reachable over HTTPS.
- **`401` from the context endpoint:** ensure Vapi's reusable bearer credential
  matches `VAPI_SERVER_SECRET`.
- **`404 no_active_call`:** the start event was not persisted before Vapi
  requested context, or the call ended/expired. Check event ordering and TTL.
- **`409 ambiguous_active_calls`:** more than one call reached the backend.
  Correct telephony concurrency/queue settings; do not make a "latest call"
  selection.
- **`503 active_call_lookup_unavailable`:** check database connectivity.
- **`401`:** ensure Vapi's reusable Bearer credential matches
  `VAPI_SERVER_SECRET`.
- **Redis unavailable:** Django falls back to active session records in the
  database. Check `VOICE_CONTEXT_REDIS_URL` if Redis use is expected.
- Sautikit and Vapi account/dashboard configuration must be performed by an
  authorized account owner. This implementation does not change live routing,
  create provider credentials, or claim that a real call was tested.

## Provider references checked

- [Sautikit call.started webhook](https://sautikit.com/developers/webhooks/call-started)
- [Sautikit call.answered webhook](https://sautikit.com/developers/webhooks/call-answered)
- [Sautikit call.completed webhook](https://sautikit.com/developers/webhooks/call-completed)
- [Sautikit call.failed webhook](https://sautikit.com/developers/webhooks/call-failed)
- [Sautikit webhooks](https://sautikit.com/developers/webhooks)
- [Sautikit number routing API](https://sautikit.com/developers/api/updateNumberRouting)
- [Vapi API Request configuration](https://docs.vapi.ai/tools/api-request/configuration.md)
- [Vapi server authentication](https://docs.vapi.ai/server-url/server-authentication.md)
