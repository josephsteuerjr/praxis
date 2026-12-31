"""Read-only phone monitoring: display metadata, never Forge payload authority."""
from . import forge_reader

TASK=('id','kind','goal','status','max_active_workers','recovery_units','activity_counts')
UNIT=('id','parent_unit_id','original_parent_unit_id','depth','ancestry_unknown','role','model','subtask','status',
      'request_status','custody','current_disposition','stale_dispositions','started','created',
      'finished','finish_reason','continuation_available','observation','liveness','process_liveness','request_ref','result_ref','payload_refs',
      'history_diagnostic','recovery')
EVENT=('seq','kind','at','tool','generation','iteration','call_id','input_ref','output_ref')
OUTCOMES=('ok','confirmed','failed','refused','partial','in_doubt','unknown')
CWD_SPACES=('praxis_container','praxis_runtime','host','windows')

def activity(tree,limit=20,cursor=''):
    from . import forge_snapshot
    return project(forge_snapshot.activity(tree,limit,cursor))


def project(page):
    def task_view(task):
        result={key:task[key] for key in TASK if key in task}
        result['agents']=[{key:unit[key] for key in UNIT if key in unit} for unit in task.get('agents',[])]
        return result
    return {**page,'active':[task_view(task) for task in page['active']],
            'recent':[task_view(task) for task in page['recent']]}

def _execution_view(receipt):
    if not isinstance(receipt,dict):
        return {}
    # Display only bounded command facts, including the distinction between an
    # observed launch directory and the caller's requested directory.
    result={}
    for key in ('handler','kind','status','command','argv','requested_argv','cwd','requested_cwd','pid','exit_code','error'):
        value=receipt.get(key)
        if isinstance(value,(int,float,bool)):result[key]=value
        elif isinstance(value,str):result[key]=value[:8000]
        elif key in ('argv','requested_argv') and isinstance(value,list):
            result[key]=[str(v)[:2000] for v in value[:100]]
    if receipt.get('cwd_space') in CWD_SPACES:
        result['cwd_space']=receipt['cwd_space']
    return result


def events(tree,task_id,unit_id,offset=0,limit=50,generation='',after_seq=0):
    page=forge_reader.events(tree,task_id,unit_id,offset,limit,generation,after_seq)
    rows=[]
    for event in page['events']:
        row={key:event[key] for key in EVENT if key in event}
        receipt=_execution_view(event.get('receipt'))
        if receipt:row['receipt']=receipt
        executions=event.get('executions')
        if isinstance(executions,list):
            row['executions']=[view for item in executions[:8] if (view:=_execution_view(item))]
        metadata=event.get('metadata') if isinstance(event.get('metadata'),dict) else {}
        outcome=event.get('outcome',metadata.get('outcome'))
        if outcome is not None:row['outcome']=outcome if outcome in OUTCOMES else 'unknown'
        target=event.get('target',metadata.get('target'))
        if isinstance(target,str):row['target']=target[:300]
        if isinstance(event.get('error'),str):row['error']=event['error'][:2000]
        if event.get('kind') in ('model_transport_error','model_response_truncated','model_recovery_stopped'):
            if event.get('reason') in forge_reader.MODEL_RECOVERY_REASONS:row['reason']=event['reason']
            if type(event.get('retry')) is bool:row['retry']=event['retry']
        rows.append(row)
    return {**page,'events':rows}
