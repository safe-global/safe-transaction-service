# Events

The Transaction Service publishes an event to RabbitMQ when it indexes or stores something
relevant for a Safe: a new transaction, a confirmation, a transfer, a configuration change, etc.
Events let you know when to query the API again, so you do not have to poll it.

Who reads what:

- **You integrate with the Safe hosted services:** you get the events as HTTP webhooks, delivered
  by the [Safe Events Service](https://github.com/safe-global/safe-events-service). The webhook
  body is the event payload. Read [Delivery rules](#delivery-rules) and
  [Events supported](#events-supported).
- **You run the Transaction Service yourself:** consume the events from your RabbitMQ, as this
  page explains, or run the Safe Events Service to get them as webhooks.

## How it works

- Events are published to a RabbitMQ **topic exchange**. The default name is
  `safe-transaction-service-events-with-topics`. The exchange is durable.
- Every Transaction Service indexes one chain. Services of different chains can publish to the
  same exchange: the chain id is part of the routing key and of the payload.
- The Safe Queue Service publishes some of the same events to the same exchange, with some
  differences: see [Events published by the Queue Service](#events-published-by-the-queue-service).
- A consumer declares its own queue and binds it to the exchange with one or more routing key
  patterns.

## Routing keys

Every event is published with a routing key of three words:

```
{chainId}.{type}.{address}
```

- `chainId`: Chain id as a decimal number, for example `1`.
- `type`: Event type, the same value as the `type` field of the payload.
- `address`: Safe address in **lower case**, with the `0x` prefix. The payload keeps the
  checksummed address.

A part that the event does not have is replaced with `_`, so the key always has three words. For
example, `REORG_DETECTED` and a delegate that is not tied to a Safe have `_` as address.

In a binding pattern, `*` matches exactly one word and `#` matches zero or more words:

| Binding pattern | Events received |
|---|---|
| `#` | Every event |
| `1.*.*` | Every event of chain `1` |
| `*.EXECUTED_MULTISIG_TRANSACTION.*` | Executed multisig transactions of every chain |
| `1.INCOMING_TOKEN.*` | Incoming token transfers of chain `1` |
| `*.*.0x5afe3855358e112b5647b952709e6165e1c1eeee` | Every event of one Safe, on every chain |
| `1.REORG_DETECTED._` | Reorgs of chain `1` |

A queue can have several bindings. Bind one pattern per event type you handle instead of `#`, so
the queue does not receive events you would discard.

## Message format

- Body: the event payload as JSON, UTF-8 encoded.
- `app_id`: `safe-transaction-service`, or `safe-queue-service` for events published by the Queue
  Service.
- `timestamp`: Unix time in seconds when the service created the message. It is not the time of
  the event: use the `timestamp` field of the payload for that.
- `content_type` (`application/json`) and `content_encoding` (`utf-8`): only set by the
  Transaction Service. Decode the body as JSON without checking them.
- Messages are persistent.

## How to integrate

1. Connect to the same RabbitMQ the Transaction Service uses (`EVENTS_QUEUE_URL`).
2. Declare the exchange with the same parameters, or only check that it exists (passive declare):
   type `topic`, durable.
3. Declare a durable queue for your service, with a name of your own. Two consumers of the same
   queue share the messages, they do not get a copy each.
4. Bind the queue with the routing key patterns you need.
5. Consume with manual acknowledgement and a prefetch limit, and acknowledge a message after
   processing it. Without a prefetch limit, one consumer takes every message in the queue.

Example with Python and [kombu](https://github.com/celery/kombu):

```python
import json

from kombu import Connection, Exchange, Queue, binding

exchange = Exchange(
    "safe-transaction-service-events-with-topics", type="topic", durable=True
)
queue = Queue(
    "my-service-events",
    bindings=[
        binding(exchange, routing_key="1.EXECUTED_MULTISIG_TRANSACTION.*"),
        binding(exchange, routing_key="1.INCOMING_TOKEN.*"),
    ],
    durable=True,
)


def process_event(message) -> None:
    payload = json.loads(message.body)
    print(message.delivery_info["routing_key"], payload)
    message.ack()


with Connection("amqp://guest:guest@localhost:5672/") as connection:
    with connection.Consumer(queue, on_message=process_event, prefetch_count=20):
        while True:
            connection.drain_events()
```

## Delivery rules

Events are a signal, not a source of truth: after an event, read the current data from the API.

- **Events are published after the data is stored.** The event is sent when the database
  transaction commits, so the API already returns the data when the event arrives.
- **No confirmations are awaited.** Events are published as soon as the data is indexed. If a
  reorg removes the block, the data is indexed again and a `REORG_DETECTED` event is published.
  No event says that a previous event is not valid anymore.
- **Events can be duplicated.** The same event is sent again if the data is processed again, for
  example after a reorg. Make the processing idempotent.
- **Events can be lost.** If RabbitMQ cannot be reached, the events are kept in the memory of the
  process and sent with the next event. They are lost if the process stops before that.
- **Events are not ordered.** Events are published by several processes, and the payload has no
  field to sort them.
- **Old data sends no events.** An event for indexed data, a multisig transaction or a
  confirmation is only published when the data is less than 60 minutes old. Indexing an old
  block, or reindexing, sends no events. Two cases are different:
  - Multisig transactions: the 60 minutes count from the last change of the transaction (a new
    confirmation, the execution), not from its creation. Deleting a transaction that did not
    change in the last 60 minutes sends no `DELETED_MULTISIG_TRANSACTION`.
  - `SAFE_CREATED`: the 60 minutes count from the moment the Safe is stored, not from the block
    time. Indexing an old block for the first time sends `SAFE_CREATED` for the Safes created in
    it.
- **Banned Safes send no events.**
- **Not trusted multisig transactions send no events.** A multisig transaction is trusted when it
  is proposed with a signature of an owner or a delegate, or by a user with the
  `history.create_trusted` permission, or when it has at least one confirmation. A transaction
  proposed without a signature sends `PENDING_MULTISIG_TRANSACTION` when it gets the first
  confirmation.

## Events supported

Fields common to every event:

- `type`: Event type.
- `chainId`: Chain id, as a decimal string.
- `address`: Safe address, checksummed. `REORG_DETECTED` does not have it, and it can be `null`
  in the delegate events.

Most events also have a `timestamp`: Unix time in seconds, as an integer. It is the block time for
on-chain events and the creation time for off-chain events, unless the event says otherwise.

| Event type | Sent when |
|---|---|
| [`SAFE_CREATED`](#safe_created) | A new Safe is indexed |
| [`PENDING_MULTISIG_TRANSACTION`](#pending_multisig_transaction) | A multisig transaction is proposed |
| [`NEW_CONFIRMATION`](#new_confirmation) | An owner confirms a multisig transaction |
| [`EXECUTED_MULTISIG_TRANSACTION`](#executed_multisig_transaction) | A multisig transaction is executed |
| [`DELETED_MULTISIG_TRANSACTION`](#deleted_multisig_transaction) | A proposed multisig transaction is deleted |
| [`MODULE_TRANSACTION`](#module_transaction) | A module executes a transaction |
| [`INCOMING_ETHER` / `OUTGOING_ETHER`](#transfers) | A Safe receives or sends the native token |
| [`INCOMING_TOKEN` / `OUTGOING_TOKEN`](#transfers) | A Safe receives or sends an ERC20 or ERC721 token |
| [`MESSAGE_CREATED` / `MESSAGE_CONFIRMATION`](#messages) | An off-chain message is created or signed by an owner |
| [`NEW_DELEGATE` / `UPDATED_DELEGATE` / `DELETED_DELEGATE`](#delegates) | A delegate is added, updated or deleted |
| [`SAFE_CONFIG_UPDATED`](#safe_config_updated) | Owners, threshold, modules, guards, fallback handler or master copy change |
| [`REORG_DETECTED`](#reorg_detected) | A chain reorg is detected |

### SAFE_CREATED

```json
{
  "address": "<Ethereum checksummed address>",
  "type": "SAFE_CREATED",
  "txHash": "<0x-prefixed-hex-string>",
  "blockNumber": "<int>",
  "chainId": "<stringified-int>"
}
```

- `txHash` and `blockNumber`: Transaction and block where the Safe was created.
- The event is published when the `setup` of the Safe is processed, so the configuration of the
  Safe is already available in the API.

### PENDING_MULTISIG_TRANSACTION

```json
{
  "timestamp": "<int>",
  "address": "<Ethereum checksummed address>",
  "type": "PENDING_MULTISIG_TRANSACTION",
  "safeTxHash": "<0x-prefixed-hex-string>",
  "to": "<Ethereum checksummed address>",
  "data": "<0x-prefixed-hex-string>" | null,
  "chainId": "<stringified-int>"
}
```

### NEW_CONFIRMATION

```json
{
  "timestamp": "<int>",
  "address": "<Ethereum checksummed address>",
  "type": "NEW_CONFIRMATION",
  "owner": "<Ethereum checksummed address>",
  "safeTxHash": "<0x-prefixed-hex-string>",
  "signatureType": "CONTRACT_SIGNATURE" | "APPROVED_HASH" | "EOA" | "ETH_SIGN" | "SECP256R1",
  "chainId": "<stringified-int>"
}
```

- `timestamp`: Block time for an on-chain approval (`approveHash`), creation time of the
  confirmation for an off-chain signature.
- When a transaction is executed, one event is sent for every owner signature of the execution
  that was not stored before, also for transactions that were never proposed to the service. Its
  `timestamp` is the block time of the execution, and its `signatureType` is the one of the
  signature (`EOA`, `ETH_SIGN`, etc.).

### EXECUTED_MULTISIG_TRANSACTION

```json
{
  "address": "<Ethereum checksummed address>",
  "type": "EXECUTED_MULTISIG_TRANSACTION",
  "safeTxHash": "<0x-prefixed-hex-string>",
  "to": "<Ethereum checksummed address>",
  "data": "<0x-prefixed-hex-string>" | null,
  "isFailed": true | false,
  "txHash": "<0x-prefixed-hex-string>",
  "executor": "<Ethereum checksummed address>",
  "chainId": "<stringified-int>"
}
```

- `isFailed`: `true` when the Safe transaction failed (`ExecutionFailure`). The Ethereum
  transaction itself was successful.
- `executor`: Sender of the Ethereum transaction.

### DELETED_MULTISIG_TRANSACTION

```json
{
  "timestamp": "<int>",
  "address": "<Ethereum checksummed address>",
  "type": "DELETED_MULTISIG_TRANSACTION",
  "safeTxHash": "<0x-prefixed-hex-string>",
  "chainId": "<stringified-int>"
}
```

- `timestamp`: Time the transaction was deleted.

### MODULE_TRANSACTION

```json
{
  "timestamp": "<int>",
  "address": "<Ethereum checksummed address>",
  "type": "MODULE_TRANSACTION",
  "module": "<Ethereum checksummed address>",
  "txHash": "<0x-prefixed-hex-string>",
  "chainId": "<stringified-int>"
}
```

### Transfers

`INCOMING_ETHER` / `OUTGOING_ETHER` for the native token:

```json
{
  "timestamp": "<int>",
  "id": "i<txHash-no-0x><traceAddress>",
  "address": "<Ethereum checksummed address>",
  "type": "INCOMING_ETHER" | "OUTGOING_ETHER",
  "txHash": "<0x-prefixed-hex-string>",
  "value": "<stringified-int>",
  "chainId": "<stringified-int>"
}
```

`INCOMING_TOKEN` / `OUTGOING_TOKEN` for ERC20 tokens. ERC721 transfers have `tokenId` instead of
`value`:

```json
{
  "timestamp": "<int>",
  "id": "e<txHash-no-0x><logIndex>",
  "address": "<Ethereum checksummed address>",
  "type": "INCOMING_TOKEN" | "OUTGOING_TOKEN",
  "tokenAddress": "<Ethereum checksummed address>",
  "txHash": "<0x-prefixed-hex-string>",
  "value": "<stringified-int>",
  "trusted": true | false,
  "chainId": "<stringified-int>"
}
```

- `address`: The Safe that receives (`INCOMING_*`) or sends (`OUTGOING_*`) the transfer. A
  transfer between two Safes sends both events.
- `id`: Transfer id, the same one the API returns: `i` + `txHash` (without the `0x` prefix) +
  `traceAddress` for the native token, `e` + `txHash` + `logIndex` for tokens. The incoming and
  outgoing events of one transfer have the same `id`, so it is unique per transfer, not per event.
- `trusted`: `true` when the token is marked as trusted in the Transaction Service.
- On chains indexed by events there are no traces, so native token transfers come from the Safe
  contract events and `traceAddress` is built from the log index:
  - `INCOMING_ETHER` is sent for every `SafeReceived` event. It is not sent on zkSync compatible
    networks, where native transfers are indexed as ERC20 transfers.
  - `OUTGOING_ETHER` is only sent for a Safe transaction with value and empty data. Ether sent
    in any other way, for example with a MultiSend or a module, sends no event.
  - The `INCOMING_ETHER` and `OUTGOING_ETHER` events of a transfer between two Safes have
    different `id`s.
- With `ETH_ERC20_INDEX_EIP7708_TRANSFERS` enabled, native token transfers are also sent as
  `INCOMING_TOKEN` / `OUTGOING_TOKEN`, with `tokenAddress`
  `0xfffffffffffffffffffffffffffffffffffffffe` (the EIP-7708 system address). The same transfer
  can also be sent as `INCOMING_ETHER` / `OUTGOING_ETHER`.

### Messages

```json
{
  "timestamp": "<int>",
  "address": "<Ethereum checksummed address>",
  "type": "MESSAGE_CREATED" | "MESSAGE_CONFIRMATION",
  "messageHash": "<0x-prefixed-hex-string>",
  "chainId": "<stringified-int>"
}
```

### Delegates

```json
{
  "address": "<Ethereum checksummed address>" | null,
  "type": "NEW_DELEGATE" | "UPDATED_DELEGATE" | "DELETED_DELEGATE",
  "delegate": "<Ethereum checksummed address>",
  "delegator": "<Ethereum checksummed address>",
  "label": "<string>",
  "expiryDateSeconds": "<int>" | null,
  "chainId": "<stringified-int>"
}
```

- `address`: Safe the delegate is valid for. `null` when the delegate is valid for every Safe of
  the delegator.
- `expiryDateSeconds`: Unix time in seconds when the delegate expires. `null` when it does not
  expire.

### SAFE_CONFIG_UPDATED

One event per change of owners, threshold, modules, guard, module guard, fallback handler or
master copy. The changes follow the Safe contract events: a `swapOwner` gives `REMOVED_OWNER`
and `ADDED_OWNER`, and `addOwnerWithThreshold` or `removeOwner` give `CHANGED_THRESHOLD` only
when the threshold value changes. The Safe creation is sent as `SAFE_CREATED`, not as this
event.

```json
{
  "timestamp": "<int>",
  "address": "<Ethereum checksummed address>",
  "type": "SAFE_CONFIG_UPDATED",
  "txHash": "<0x-prefixed-hex-string>",
  "change": "<string>",
  "data": { ... },
  "status": {
    "owners": ["<Ethereum checksummed address>"],
    "threshold": "<int>",
    "nonce": "<int>",
    "enabledModules": ["<Ethereum checksummed address>"],
    "guard": "<Ethereum checksummed address>",
    "moduleGuard": "<Ethereum checksummed address>",
    "fallbackHandler": "<Ethereum checksummed address>",
    "masterCopy": "<Ethereum checksummed address>"
  },
  "chainId": "<stringified-int>"
}
```

- `change` and `data`:

  | `change` | `data` |
  |---|---|
  | `ADDED_OWNER` / `REMOVED_OWNER` | `{"owner": "<Ethereum checksummed address>"}` |
  | `CHANGED_THRESHOLD` | `{"threshold": "<int>"}` |
  | `ENABLED_MODULE` / `DISABLED_MODULE` | `{"module": "<Ethereum checksummed address>"}` |
  | `CHANGED_GUARD` | `{"guard": "<Ethereum checksummed address>"}` |
  | `CHANGED_MODULE_GUARD` | `{"moduleGuard": "<Ethereum checksummed address>"}` |
  | `CHANGED_FALLBACK_HANDLER` | `{"fallbackHandler": "<Ethereum checksummed address>"}` |
  | `CHANGED_MASTER_COPY` | `{"masterCopy": "<Ethereum checksummed address>"}` |

- `status`: Safe configuration right after that change, not after the whole transaction. Events
  are not ordered, so do not take the `status` of the last event received as the current state
  of the Safe; query the API for it.
  - Chains indexed by traces: every change of one Safe call shares the status after the call.
    The `REMOVED_OWNER` and `ADDED_OWNER` of a `swapOwner` have the same status.
  - Chains indexed by events: every contract event has its own status. The `REMOVED_OWNER` of a
    `swapOwner` has one owner less, and a `removeOwner` that also changes the threshold sends
    `REMOVED_OWNER` with the old threshold.
  - On every chain, a MultiSend with several Safe calls gives one status per call.
- An unset guard or module guard is the null address (`0x0000000000000000000000000000000000000000`).
- On chains indexed by traces, a master copy change done with a `SafeMigration` delegatecall
  (`migrateSingleton` / `migrateL2Singleton`) does not send `CHANGED_MASTER_COPY` yet.
- `txHash`, `address`, `change` and `data` are not unique: a MultiSend can repeat the same change
  in one transaction.

### REORG_DETECTED

```json
{
  "type": "REORG_DETECTED",
  "blockNumber": "<int>",
  "chainId": "<stringified-int>"
}
```

- `blockNumber`: Oldest block affected by the reorg. Indexing restarts 10 blocks before it, so
  the events of those blocks can also be sent again.

## Events published by the Queue Service

The Queue Service publishes `PENDING_MULTISIG_TRANSACTION`, `NEW_CONFIRMATION`,
`DELETED_MULTISIG_TRANSACTION`, `MESSAGE_CREATED`, `MESSAGE_CONFIRMATION` and the delegate events
for the data it stores. The payloads are the ones of [Events supported](#events-supported), with
these differences:

- Read the data of these events from the Queue Service API. The Transaction Service copies it
  every 5 seconds, so its API can still return nothing or old data when the event arrives.
- Every write publishes an event: the 60 minutes and trusted rules of
  [Delivery rules](#delivery-rules) do not apply.
- When RabbitMQ cannot be reached, up to 10,000 events are kept in memory. When this buffer is
  full, the oldest events are lost.
- `PENDING_MULTISIG_TRANSACTION`, `DELETED_MULTISIG_TRANSACTION`, `MESSAGE_CREATED` and
  `MESSAGE_CONFIRMATION` have no `timestamp`.
- `PENDING_MULTISIG_TRANSACTION` has the zero address as `to` when the transaction has no `to`.
- In the delegate events, `expiryDateSeconds` is always `null`, and `label` is an empty string in
  `DELETED_DELEGATE`.
- A delegate that is valid for every chain is published with chain id `0`, in the payload and in
  the routing key.

## Configuration

Environment variables of the Transaction Service:

| Variable | Default | Description |
|---|---|---|
| `EVENTS_QUEUE_URL` | Not set | AMQP URL of RabbitMQ, for example `amqp://guest:guest@rabbitmq:5672/`. No events are published when it is not set |
| `EVENTS_QUEUE_TOPIC_EXCHANGE_NAME` | `safe-transaction-service-events-with-topics` | Name of the topic exchange |
| `EVENTS_QUEUE_POOL_CONNECTIONS_LIMIT` | `20` | Maximum RabbitMQ connections per process |
| `ETH_ERC20_INDEX_EIP7708_TRANSFERS` | `False` | Index the EIP-7708 native token transfer logs as ERC20 transfers, so they also send `INCOMING_TOKEN` / `OUTGOING_TOKEN` |
| `DISABLE_SERVICE_EVENTS` | `False` | Set to `True` to stop publishing events, for example to speed up the first sync of a chain. `REORG_DETECTED` and the delegate events are still published |
