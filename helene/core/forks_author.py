"""The normal memory_compact author path in an admitted Store.

The selection planner, policy and receipt verifier remain Life's. A draft is
not authority: check the exact wake, incarnation, source bytes, order and the
predecessor again under the gate. No ordinary writer edits a predecessor's
links. Hot events are uncovered, so they cannot overlap a rolling predecessor.
For tier merges the selected branches can overlap; prove disjointness explicitly.
"""
from __future__ import annotations

import contextlib
import json
import tempfile
from pathlib import Path

import forks_compact as compact
import forks_inspect as inspect
import forks_runtime
import memory_life as life
import memory_provenance as proof
import telegram_routes as routes


class Author:
    def __init__(self, store, wake, place, *, account=None, revisions=None):
        self.store, self.db = store, store.db
        self.wake, self.place = str(wake), place
        self.group = bool(life._GROUP_KEY.fullmatch(self.wake))
        import forks_botapi
        self.eligible = None
        if forks_botapi.present(self.db, place):
            self.eligible = (forks_botapi.history_ids(store, self.wake, account, revisions, fold=True)
                             if account and revisions is not None else frozenset())
        self.scope, self.includes = life.group_compact_scope(self.wake, botapi_account=account)
        self.bound = life.bindings()
        if self.bound != store.bindings or store.resolve(self.wake) != place:
            raise ValueError('place changed')

    def belongs(self, row):
        chat = row['chat_id']
        mid = (proof.telegram_message_key(row) or (None,None))[1]
        return ((self.eligible is None or row['id'] in self.eligible)
                and proof.same_conversation(chat,self.place,self.bound)
                and (not self.group or self.includes(chat,mid)))

    def hot(self):
        rows = []
        for body, flag in self.db.execute('''SELECT body,unprovable FROM ev INDEXED BY ev_hot
                WHERE place=? AND current=1 AND covered=0 AND unprovable<>2 ORDER BY ts,id''',(self.place,)):
            event = json.loads(body)
            if self.belongs(event):
                row, = life._conversation_hot_rows([event])
                if flag:
                    row['unprovable'] = True
                rows.append(row)
        return rows

    def previous(self, accepting):
        if self.eligible is None:
            prior = compact._previous(self.store,self.place,self.wake,self.scope,self.includes)
        else:
            import forks_botapi
            visible = forks_botapi._frontier(self.db, self.place, self.eligible)
            tip = life._latest_frontier_compact(meta for meta, text in visible.values())
            prior = compact.predecessor(self.store, self.place, tip['id']) if tip else None
        if accepting and not prior:
            for cid, in self.db.execute('''SELECT id FROM fold_refresh
                    WHERE place=? ORDER BY id DESC''',(self.place,)):
                if inspect._eligible(self.db,cid,self.wake,self.place):
                    return dict(id=cid,error='previous_compact_needs_refresh')
        return prior

    def refresh(self, compact_id=None):
        snapshot = inspect.refresh_snapshot(self.store,self.place,compact_id)
        # A peer-wide current winner can belong to a different topic. It
        # invalidates the old recap but never grants a right to fold its bytes.
        for group in snapshot['groups'].values():
            if (not all(self.belongs(row) for row in group['target_rows']) or
                    not all(inspect._eligible(self.db,cid,self.wake,self.place) for cid in group['root_ids'])):
                group['target_error'] = 'room_scope_changed'
        if self.eligible is not None and not compact_id:
            # A different account's debt is still real but must not block
            # the visible account's refresh or become its fold input.
            snapshot['unresolved_groups'] = [g for g in snapshot['unresolved_groups']
                                             if g.get('target_error') != 'room_scope_changed']
        return snapshot

    def _leaves(self, cid):
        # Every admitted subtree is a DAG with no repeated leaf underneath a
        # single parent. Intersections are possible only BETWEEN selected roots.
        return {eid for eid, in self.db.execute('''WITH RECURSIVE tree(id) AS (
                VALUES(?) UNION ALL SELECT e.source FROM tree t CROSS JOIN fold_edge e
                WHERE e.parent=t.id AND e.kind='fold')
                SELECT e.source FROM tree t CROSS JOIN fold_edge e
                WHERE e.parent=t.id AND e.kind='event' ''',(cid,))}

    def tier(self):
        for tier, in self.db.execute('''SELECT tier FROM pressure WHERE place=? AND tier<=16
                                        AND n>=? ORDER BY tier''',(self.place,life.TIER_HI)):
            seen, sources, inputs = set(), [], []
            for cid, in self.db.execute('''SELECT id FROM fold INDEXED BY life_tier WHERE place=?
                    AND tier=? AND presentable=1 AND shown_parents=0 ORDER BY first_epoch,id''',(self.place,tier)):
                if not inspect._eligible(self.db,cid,self.wake,self.place):
                    continue
                leaves = self._leaves(cid)
                if self.eligible is not None and not leaves <= self.eligible:
                    continue
                if not seen.isdisjoint(leaves):
                    continue
                meta = json.loads(inspect._lookup(self.db,cid)[2])
                if len(leaves) != meta['event_count'] or not proof.same_conversation(
                        meta['chat_id'],self.place,self.bound):
                    raise ValueError('tier evidence changed')
                source = life._frontier_input(meta,self.wake)
                if not source['text']:
                    raise ValueError('missing tier input')
                seen.update(leaves)
                sources.append(meta)
                inputs.append(source)
                if len(sources) >= max(1,life.TIER_HI-life.TIER_LO):
                    break
            if len(sources) >= 2:
                return dict(tier=tier,sources=sources,inputs=inputs)
        return None

    def verify(self, payload, provenance):
        kind, inputs = payload['kind'], payload['inputs']
        ids = [r['id'] for r in inputs]
        if (payload.get('projection') != self.store.incarnation or payload.get('author_wake') != self.wake
                or not inputs or len(ids) != len(set(ids)) or bool(provenance) != bool(payload.get('purpose'))):
            return 'selection_mismatch'
        if kind == 'hot':
            hot = life._drop_unprovable_inputs(self.hot(),self.place)
            selected = set(ids)
            if [r for r in hot if r['id'] in selected] != inputs:
                return 'state_changed'
            if not provenance and self.previous(False) != payload.get('previous_compact'):
                return 'previous_compact_changed'
            if provenance and payload.get('previous_compact'):
                return 'selection_mismatch'
        elif kind == 'refresh':
            if (not isinstance(payload.get('stale_ids'),list) or not payload['stale_ids']
                    or not isinstance(payload['stale_ids'][0],str)):
                return 'selection_mismatch'
            group = life._refresh_group(self.refresh(payload['stale_ids'][0]),payload['group_id'])
            if (not group or group['target_error'] or group['receipt_complete']
                    or any(group[key] != payload[key] for key in ('root_ids','target_ids','stale_ids'))):
                return 'state_changed'
            rows = [r for i,r in enumerate(group['target_rows']) if i not in group['covered_positions']]
            if inputs != rows[:len(inputs)]:
                return 'state_changed'
        elif kind == 'tier':
            current = self.tier()
            if (not current or len(inputs)<2 or current['inputs'][:len(inputs)] != inputs
                    or current['sources'][:len(inputs)] != payload['sources']):
                return 'state_changed'
            return None
        else:
            return 'selection_mismatch'
        compact._prove(self.store, (dict(id=r['id'],line=r['text']) for r in inputs)
                       if kind == 'refresh' else inputs)
        return None

    def publish(self, selection, payload, summary, provenance):
        kind, inputs = payload['kind'], payload['inputs']
        ids = [r['id'] for r in inputs]
        prior = (payload.get('previous_compact') or {}) if kind == 'hot' else {}
        threads = prior.get('open_threads','')
        if kind == 'tier':
            sources = payload['sources']
            first, last = life._tier_fold_bounds(sources)
            tier = sources[0]['tier']+1
            depth = max(r['depth'] for r in sources)+1
            count = sum(r['event_count'] for r in sources)
        else:
            times = [r['ts'] for r in inputs]
            if prior:
                times.extend([prior['first_ts'],prior['last_ts']])
            first, last = min(times),max(times)
            tier, depth = prior.get('tier',1), prior.get('depth',0)+1
            count = len(inputs)+prior.get('event_count',0)
        with tempfile.TemporaryDirectory(prefix='.compact-proof-',dir=life.LIFE_DIR) as private:
            staged = Path(private)/'candidate'
            meta = life._write_compact(self.place,dict(summary=summary),tier=tier,depth=depth,
                source_events=[] if kind=='tier' else ids,
                source_compacts=ids if kind=='tier' else [prior['id']] if prior else [],
                event_count=count,continued=bool(payload['continued'] or prior.get('continued')),
                first_ts=first,last_ts=last,staged_at=staged,inherited_open_threads=threads,
                source_note=('Mechanical availability repair; not Praxis-authored. '+
                             json.dumps(provenance,ensure_ascii=False,sort_keys=True) if provenance else ''))
            target = life.BASE/meta['path']
            target.parent.mkdir(parents=True,exist_ok=True)
            parsed, recap = life._read_compact_candidate(target,self.place,staged_at=staged)
            raw = staged.read_bytes()
            text = raw.decode('utf8')
            _, indexed = proof._compact_file_index(target,life.MEM_DIR,text=text)
            if (parsed != meta or indexed.get(meta['id']) != meta or recap != summary
                    or life._compact_section(text,'Открытые нити') != threads
                    or inspect._lookup(self.db,meta['id'])):
                raise ValueError('compact readback failed')
            lock = routes.locked_read_scope(self.wake) if self.group else contextlib.nullcontext(self.scope)
            with lock as scope:
                if scope != self.scope or self.bound != life.bindings():
                    raise ValueError('room scope changed')
                try:
                    self.store.published(self.place,target,staged,expected=raw)
                except forks_runtime.LinkedButUnconfirmed:
                    return dict(ok=False,reason='linked_reconciliation_required',linked=True,
                                compact_id=meta['id'],path=meta['path'],retained_text=summary)
        # Admission committed. A failed secondary write is not permission to
        # publish twice; preserve the compact ID and the actual coverage.
        result = dict(ok=True,folded=len(ids),compact_id=meta['id'],path=meta['path'],source_ids=ids,
                      recap=summary,surface='episodic_memory_not_current_tool_history')
        if prior:
            result.update(merged_compact_id=prior['id'],history_preserved=True)
        try:
            result['hot'] = inspect.stream(self.db,self.place)['hot']
            if kind == 'hot':
                life._write_episodes(self.place,meta['id'],inputs,[],payload['continued'])
            if kind == 'refresh':
                group = life._refresh_group(self.refresh(payload['stale_ids'][0]),payload['group_id'])
                life._append_refresh_receipt(self.place,group,group['replacement_compact_ids'])
                result['remaining_count'] = group['remaining_count']
            else:
                life.append_event('memory_compact',chat_id=self.place,
                    text=f"{'Maintenance model' if provenance else 'Author'} → {meta['id']}",
                    source='maintenance_model' if provenance else 'acting_agent',refs=ids,
                    meta=dict(compact_id=meta['id'],tier=tier,selection=selection,
                              **({'repair_provenance':provenance} if provenance else {})))
            life._complete_authored_fold_request(self.place, meta['id'], len(ids), result['hot'])
            life.clear_fold_offer(self.place)
        except Exception:
            life.log.exception('published compact; secondary evidence incomplete')
            result['receipt_incomplete'] = True
        return result


def apply(store, wake, selection, payload, summary, provenance):
    place = payload['place']
    try:
        with life._author_guard(wake, place) as author:
            if not author or author.store is not store:
                raise ValueError('author store changed')
            reason = author.verify(payload,provenance)
            if not reason:
                return author.publish(selection,payload,summary,provenance)
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as exc:
        life.log.warning('author proof unavailable: %s',type(exc).__name__)
        reason = 'compact_evidence_unavailable'
    return dict(ok=False,reason=reason,folded=0,retained_text=summary)
