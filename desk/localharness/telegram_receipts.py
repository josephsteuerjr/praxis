"""Bot API acceptance receipts. An ambiguous HTTP result is never resent blindly."""
import hashlib
import json
import os
from pathlib import Path
import time


class UnknownDelivery(RuntimeError):
    # The embedded kernel and the desktop may import this module under
    # different package names. Preserve the classification across that seam.
    delivery_unknown = True


class PartialDelivery(UnknownDelivery):
    """Only a confirmed prefix can be reported. Never repeat it under a new key."""
    def __init__(self, first, count, total):
        super().__init__(f"Telegram confirmed {count} of {total} parts, first ID {first}")
        self.confirmed_prefix = (str(first), count, total)


def in_turn(tree, intent, operation):
    """Fence the same content across different tool keys after a lost response.

    The per-key receipt stays authoritative. This second, short-lived marker
    covers all parts of one message in this run, including a retry after restart.
    Nothing in it identifies the destination or stores the message.
    """
    if not intent:
        return operation()
    root = Path(tree)/'memory/.state/telegram-receipts'
    root.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
    marker = root / ("intent-" + name + ".pending")
    try:
        with marker.open("xb") as stream:
            stream.write(b"1")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        try:
            saved = json.loads(marker.read_bytes())
            if isinstance(saved, dict):
                first, count, total = saved["prefix"]
                if (str(first).isdecimal() and type(count) is int and type(total) is int
                        and 0 < count < total):
                    raise PartialDelivery(first, count, total) from exc
        except (OSError, KeyError, TypeError, ValueError):
            pass
        raise UnknownDelivery("Matching Telegram delivery pending in this turn") from exc
    try:
        result = operation()
    except PartialDelivery as exc:
        # Enrich an existing fence atomically. If storage fails, its original
        # generic marker and the individual part receipts still prevent replay.
        try:
            from localharness.package_notice import write
            write(marker, {"prefix": list(exc.confirmed_prefix)})
        except Exception:
            pass
        raise
    except UnknownDelivery:
        raise
    except Exception:
        # The per-key layer only propagates definite refusals or preflight errors.
        marker.unlink(missing_ok=True)
        raise
    try:
        marker.unlink(missing_ok=True)
    except OSError as exc:
        raise UnknownDelivery("Could not close the Telegram intent") from exc
    return result


class BotApiDeliveryRefused(RuntimeError):
    permanent = True
    def __init__(self, code):
        self.code = int(code)
        super().__init__(f'Telegram permanently refused delivery ({self.code}); original text is retained')


def once(tree, key, identity, send, *, preflight=None, reconcile_only=False):
    from localharness.package_notice import write
    root = Path(tree)/'memory/.state/telegram-receipts'
    root.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(str(key).encode()).hexdigest()
    path, lease = root/(name+'.json'), root/(name+'.sending')

    def previous():
        try: row = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError: return None
        except (OSError, ValueError) as exc:
            raise UnknownDelivery('Telegram delivery receipt is unreadable; inspect '+name) from exc
        if not isinstance(row, dict) or row.get('identity') != identity:
            raise UnknownDelivery('Telegram delivery identity differs from its receipt; inspect '+name)
        return row

    def accepted(row):
        result = row.get('result')
        if not isinstance(result, dict) or not result.get('message_id'):
            raise UnknownDelivery('Telegram acceptance receipt has no message ID; inspect '+name)
        return result

    row = previous()
    if row and row.get('state') == 'accepted': return accepted(row)
    if row and row.get('state') == 'refused': raise BotApiDeliveryRefused(row['code'])
    if (row and row.get('state') != 'retryable') or (reconcile_only and not row):
        raise UnknownDelivery('Telegram acceptance is unknown; automatic resend suspended; receipt '+name)
    try:
        fd = os.open(lease, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise UnknownDelivery('Telegram delivery is already claimed; inspect '+name) from exc
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as held:
            held.write(str(os.getpid()));held.flush();os.fsync(held.fileno())
        # Recheck after acquiring the claim: a competing sender may have finished.
        row = previous()
        if row and row.get('state') == 'accepted': return accepted(row)
        if row and row.get('state') == 'refused': raise BotApiDeliveryRefused(row['code'])
        if (row and row.get('state') != 'retryable') or (reconcile_only and not row):
            raise UnknownDelivery('Telegram acceptance is unknown; inspect '+name)
        record = {'schema':1, 'identity':identity, 'state':'sending', 'at':time.time()}
        write(path,record)  # durable intent BEFORE the HTTP side effect
        if preflight is not None:
            try:
                preflight()
            except Exception:
                # The operation has provably not been invoked yet. A later
                # explicit retry must pass the same checks from scratch.
                write(path, {**record, "state": "retryable"})
                raise
        try:
            result = send()
        except Exception as exc:
            code = getattr(exc, 'code', None)
            if code == 429:
                write(path,{**record,'state':'retryable'})
            elif isinstance(code, int) and 400 <= code < 500:
                write(path,{**record,'state':'refused','code':code})
            else:
                # Keep the sending receipt even if reporting the error is interrupted.
                raise UnknownDelivery('Telegram HTTP result is unknown; receipt '+name) from exc
            raise
        if not isinstance(result, dict) or not result.get('message_id'):
            raise UnknownDelivery('Telegram returned no acceptance ID; receipt '+name)
        receipt = {k:result[k] for k in ('message_id','date') if k in result}
        try:
            write(path,{**record,'state':'accepted','result':receipt})
        except Exception as exc:
            raise UnknownDelivery('Telegram returned an ID but its receipt could not be saved') from exc
        return receipt
    finally:
        lease.unlink(missing_ok=True)
