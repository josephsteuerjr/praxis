/** An index over the verified, filtered request. Keep order, role, message
 * and block positions. Never fetch links or interpret text as HTML. */
export type Data = Record<string,unknown>;
export type RequestData = {
  run:string; call_id:string; available:boolean; verified?:boolean; reason?:string;
  at:string; bytes:number; sha256:string; status:string; fallback:boolean;
  hidden:number; omitted:boolean; system:unknown; messages:unknown[]; tools:unknown[];
};
export type Group = "system"|"messages"|"tools";
export type Leaf = {
  group:Group; title:string; path:string; label:string; text?:string; data:unknown;
  value?:unknown; schema?:Data; link?:number; source?:number; pair?:string;
  original?:string; level?:number; accent?:string;
};
export const object=(x:unknown):Data=>x && typeof x==="object" && !Array.isArray(x)?x as Data:{};
export const str=(x:unknown)=>typeof x==="string"?x:"";
export const json=(x:unknown)=>JSON.stringify(x,null,2)??"";
export const list=(x:unknown)=>Array.isArray(x)?x as unknown[]:x==null?[]:[x];
const preview=(text:string)=>text.trim().slice(0,155).split("\n")[0].replace(/^#+\s*/,"").replace(/\s+/g," ").slice(0,95);

export function decode(text:string):unknown {
  const t=text.trim();
  if(!((t.startsWith("{")&&t.endsWith("}"))||(t.startsWith("[")&&t.endsWith("]"))))return undefined;
  try{return JSON.parse(t)}catch{return undefined}
}

/** Heading boundaries outside code fences. Offsets also allow the unformatted
 * text of every section to be read and copied without guessing separators. */
function sections(text:string) {
  const starts:{at:number;level:number;heading:string}[]=[];
  let fence="";
  for(const m of text.matchAll(/^(?:[ \t]{0,3})(?:(#{1,5})[ \t]+([^\n]+)|(\x60{3,}|~{3,}))/gm)){
    if(m[3]){if(!fence)fence=m[3][0];else if(fence===m[3][0])fence="";continue}
    if(!fence && starts.length<800)starts.push({at:m.index!,level:m[1].length,heading:m[2].trim()});
  }
  if(!starts.length||starts[0].at)starts.unshift({at:0,level:0,heading:""});
  // The outline points into one text. Do not split a long paragraph or code fence.
  return starts.map((heading,i)=>({
    ...heading, text:text.slice(heading.at,starts[i+1]?.at??text.length)
  }));
}

export function parseRequest(req:RequestData) {
  const leaves:Leaf[]=[];
  const calls=new Map<string,number[]>(), replies=new Map<string,number[]>(), tools=new Map<string,number>();
  const callNames=new Map<number,string>();
  function add(row:Leaf){
    leaves.push(row);
    return leaves.length-1;
  }
  function content(group:Group,path:string,label:string,raw:unknown,meta:Data,serial:number){
    const b=object(raw);
    const type=str(b.type);
    const common={group,path,label,data:raw};
    const id=str(b.id)||str(b.call_id);
    const ref=str(b.tool_use_id)||str(b.tool_call_id)||str(meta.tool_call_id)||str(b.call_id);
    if(["tool_use","server_tool_use","function_call","function"].includes(type)||b.function){
      const method=object(b.function);
      const name=str(b.name)||str(method.name)||"Инструмент";
      const args=b.input??method.arguments??b.arguments??{};
      const value=typeof args==="string"?decode(args)??args:args;
      const i=add({...common,label:"Вызов инструмента · "+serial,title:name,value,pair:id,accent:"use",original:typeof args==="string"?args:undefined});
      callNames.set(i,name);
      if(id)calls.set(id,[...(calls.get(id)||[]),i]);
      return;
    }
    if(type==="tool_result"||type==="function_call_output"||meta.role==="tool"){
      const data=meta.role==="tool" ? (b.text??raw) : b.content??b.output;
      const value=typeof data==="string"?decode(data)??data:data;
      const i=add({...common,label:(b.is_error?"Ошибка инструмента":"Результат")+" · "+serial,title:str(b.name)||str(meta.name)||"Ответ инструмента",
                   value,original:typeof data==="string"?data:undefined,pair:ref,accent:b.is_error?"error":"result"});
      if(ref)replies.set(ref,[...(replies.get(ref)||[]),i]);
      return;
    }
    if(b.omitted || type==="omitted"){
      const title=type==="omitted"?"Скрытый блок":type.includes("image")?"Изображение":"Вложение";
      add({...common,title,text:"Содержимое этого блока скрыто.",accent:"muted"});return;
    }
    const body=typeof raw==="string"?raw:typeof b.text==="string"?b.text:undefined;
    if(body===undefined){
      add({...common,title:type||label,value:raw});return;
    }
    const parsed=decode(body);
    if(parsed!==undefined){add({...common,title:label+" · JSON",value:parsed,original:body});return}
    const parts=sections(body);
    parts.forEach(p=>{
      const title=p.heading||preview(p.text)||label+" "+serial;
      add({...common,title,level:p.level,text:p.text});
    });
  }
  list(req.system).forEach((block,i)=>content("system",Array.isArray(req.system)?"system["+i+"]":"system","Системный блок "+(i+1),block,{},i+1));
  const roles:Record<string,string>={user:"Вход",assistant:"Пракс",system:"Система",developer:"Разработчик",tool:"Инструмент"};
  req.messages.forEach((raw,i)=>{
    const m=object(raw);
    const role=str(m.role);
    const label=(Object.hasOwn(roles,role)?roles[role]:role||"Сообщение")+" · "+(i+1);
    const path="messages["+i+"]";
    const blocks=list(m.content);
    if(!blocks.length&&!list(m.tool_calls).length)add({group:"messages",title:label,label,path,data:raw,value:raw});
    blocks.forEach((block,n)=>content("messages",path+".content"+(Array.isArray(m.content)?"["+n+"]":""),label,block,m,i+1));
    list(m.tool_calls).forEach((block,n)=>content("messages",path+".tool_calls["+n+"]",label,block,m,i+1));
  });
  req.tools.forEach((raw,i)=>{
    const t=object(raw), tool=t.function?object(t.function):t;
    const name=str(tool.name)||"Инструмент "+(i+1);
    const schema=object(tool.input_schema??tool.parameters);
    const row=add({group:"tools",path:"tools["+i+"]",title:name,label:"Описание инструмента",text:str(tool.description),
      data:raw,schema:Object.keys(schema).length?schema:undefined,value:!tool.name?raw:undefined});
    if(tools.has(name))tools.set(name,-1);else tools.set(name,row);
  });
  for(const [i,name] of callNames){
    const entry=leaves[i];
    const schema=tools.get(name);
    if(schema!=null && schema>=0)entry.source=schema;
    if(!entry.pair||calls.get(entry.pair)?.length!==1)continue;
    const reply=replies.get(entry.pair);
    if(reply?.length===1){
      const j=reply[0];
      entry.link=j;leaves[j].link=i;leaves[j].title=name;
    }
  }
  return leaves;
}
