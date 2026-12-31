import { decode, json, object, str, type Leaf, type Data } from "./request-parse";

export function node<K extends keyof HTMLElementTagNameMap>(tag:K,cls="",text=""){
  const n=document.createElement(tag);n.className=cls;
  if(tag==="pre"&&text.length>5000)chunks(n,text,false);else n.textContent=text;
  return n;
}
export function button(title:string,action:()=>void,cls=""){
  const b=node("button",cls,title);b.type="button";b.onclick=action;return b;
}

// Plain DOM only. Model text, including a Markdown link or an HTML tag,
// is never trusted as a URL, a command, an attribute or HTML.
// Bound line-breaking work on very long lines. Never drop bytes, duplicate
// headings, change the JSON or add page breaks to the reader.
export function chunks(parent:HTMLElement,text:string,rich:boolean){
  parent.replaceChildren();
  for(let offset=0;offset<text.length;){
    let end=Math.min(text.length,offset+3000);
    if(end<text.length){
      const nl=text.lastIndexOf("\n",end-1),space=text.lastIndexOf(" ",end-1);
      if(nl>offset+2100)end=nl+1;
      else if(space>offset+2100)end=space+1;
      else if(/[\uD800-\uDBFF]/.test(text[end-1]))end--;
    }
    const part=node("span","rq-flow");
    const value=text.slice(offset,end);
    if(rich)inline(part,value);else part.textContent=value;
    parent.append(part);offset=end;
  }
}

function inline(p:HTMLElement,text:string){
  if(text.length>5000){chunks(p,text,true);return}
  let at=0;
  for(const m of text.matchAll(/\x60([^\x60\n]{1,1400})\x60|\*\*([^*\n]{1,380})\*\*/g)){
    if(at<m.index!)p.append(text.slice(at,m.index));
    p.append(node(m[1]?"code":"strong","",m[1]||m[2]));at=m.index!+m[0].length;
  }
  p.append(text.slice(at));
}

export function prose(target:HTMLElement,text:string){
  const fragment=document.createDocumentFragment();
  let code:string[]|undefined,sign="",lines:string[]=[];
  const flush=()=>{
    if(!lines.length)return;
    const p=node("p");inline(p,lines.join("\n"));fragment.append(p);lines=[];
  };
  const end=()=>{fragment.append(node("pre","rq-code",code!.join("\n")));code=undefined};
  for(const line of text.split(/\r?\n/)){
    const f=line.match(/^\s{0,3}(\x60{3,}|~{3,})/);
    if(f && (!code||sign===f[1][0])){flush();if(code)end();else{sign=f[1][0];code=[]}continue}
    if(code){code.push(line);continue}
    if(!line.trim()){flush();continue}
    const h=line.match(/^\s{0,3}(#{1,6})\s+(.+)$/);
    const bullet=line.match(/^(\s*)([-+*•]|\d+[.)])\s+(.+)/);
    if(h){flush();const e=node(h[1].length<3?"h2":"h3");inline(e,h[2]);fragment.append(e)}
    else if(/^\s*[-=_─]{3,}\s*$/.test(line)){flush();fragment.append(node("hr"))}
    else if(bullet){
      flush();const p=node("div","rq-point");const v=node("span");inline(v,bullet[3]);
      p.append(node("span","",bullet[2].length===1?"•":bullet[2]),v);fragment.append(p);
    }else if(/^>\s/.test(line)){
      flush();const p=node("blockquote");inline(p,line.slice(2));fragment.append(p);
    }else lines.push(line);
  }
  flush();if(code)end();target.append(fragment);
}

const types:Record<string,string>={string:"строка",number:"число",integer:"целое",boolean:"да / нет",array:"список",object:"объект",null:"пусто"};
function schemaBox(parent:HTMLElement,schema:Data,depth=0){
  const required=Array.isArray(schema.required)?schema.required:[];
  const props=Object.entries(object(schema.properties));
  if(!props.length||depth>=5){valueBox(parent,schema);return}
  for(const [name,field] of props){
    const fieldBox=node("div","rq-param"),d=object(field),type=str(d.type);
    const h=node("div","rq-field");h.append(node("code","",name));
    if(type)h.append(node("small","",Object.hasOwn(types,type)?types[type]:type));
    if(required.includes(name))h.append(node("small","rq-required","обязательный"));
    fieldBox.append(h);
    if(d.description)prose(fieldBox,str(d.description));
    if(d.enum && Array.isArray(d.enum))fieldBox.append(node("div","rq-extra","Варианты · "+d.enum.map(x=>typeof x==="string"?x:json(x)).join(" / ")));
    if(d.default!==undefined)fieldBox.append(node("div","rq-extra","По умолчанию · "+json(d.default)));
    const inner=type==="array"?object(d.items):d;
    if(inner.properties){
      const fold=node("details");fold.append(node("summary","","Вложенные поля"));
      schemaBox(fold,inner,depth+1);
      fieldBox.append(fold);
    }
    const extra=Object.fromEntries(Object.entries(d).filter(([k])=>!["type","description","enum","default","properties","required"].includes(k)));
    if(Object.keys(extra).length){
      const more=node("details");more.append(node("summary","","Правила поля"),node("pre","rq-code",json(extra)));fieldBox.append(more);
    }
    parent.append(fieldBox);
  }
}

function valueBox(parent:HTMLElement,value:unknown,depth=0){
  if(value===undefined)return;
  const data=object(value);
  if(data.omitted||data.type==="omitted"){parent.append(node("p","rq-extra","Содержимое скрыто."));return}
  if(depth>=6){parent.append(node("pre","rq-code",json(value)));return}
  if(typeof value==="string"){
    const decoded=decode(value);
    if(decoded!==undefined)valueBox(parent,decoded,depth+1);
    else if(value.length>32000)parent.append(node("pre","rq-code",value));
    else if(value.length)prose(parent,value);
    else parent.append(node("code","","\"\""));
    return;
  }
  if(value===null||typeof value!=="object"){parent.append(node("code","",String(value)));return}
  if(data.type==="text"&&typeof data.text==="string"){valueBox(parent,data.text,depth+1);return}
  if(!Object.keys(value).length){parent.append(node("p","rq-extra",Array.isArray(value)?"Пустой список":"Нет полей"));return}
  const list=node("dl","rq-values");const entries=Object.entries(value);
  if(entries.length>320){parent.append(node("pre","rq-code",json(value)));return}
  entries.forEach(([k,v],i)=>{
    const key=Array.isArray(value)?"№ "+(i+1):k;
    const line=node("div"),detail=node("dd");
    if(typeof v==="string"&&/^(code|command|script|diff|patch|query|sql|cmd|stdout|stderr)$/.test(k))detail.append(node("pre","rq-code",v));
    else valueBox(detail,v,depth+1);
    line.append(node("dt","",key),detail);list.append(line);
  });
  parent.append(list);
}

export function paper(page:HTMLElement,item:Leaf,jump:(i:number)=>void,mode:string){
  page.replaceChildren();
  if (!page.hasAttribute("data-continued")) {
    const meta=node("div","rq-meta");
    meta.append(node("strong","",item.label));
    if (item.pair) meta.append(node("span","rq-pair",item.pair));
    if (object(item.data).cache_control) meta.append(node("span","","Кэш"));
    meta.title=item.path;
    page.append(meta);
  }
  const links=node("div","rq-links");
  if(item.link!=null)links.append(button(item.accent==="use"?"К результату ↓":"К вызову ↑",()=>jump(item.link!)));
  if(item.source!=null)links.append(button("Описание инструмента →",()=>jump(item.source!)));
  if(links.childElementCount)page.append(links);
  if(mode==="literal"&&item.group!=="tools"){
    page.append(node("pre","rq-literal",item.original??item.text??(typeof item.value==="string"?item.value:json(item.value??item.data))));return;
  }
  if(item.group==="tools"||item.accent)page.insertBefore(node("h2","rq-tool-title",item.title),links.parentNode?links:null);
  if(item.text!=null)prose(page,item.text);
  if(item.value!==undefined)valueBox(page,item.value);
  if(item.schema){
    page.append(node("h3","","Параметры"));
    schemaBox(page,item.schema);
    const rest=Object.fromEntries(Object.entries(item.schema).filter(([key])=>!["type","properties","required"].includes(key)));
    if(Object.keys(rest).length){
      const d=node("details");d.append(node("summary","","Общие правила"),node("pre","rq-code",json(rest)));page.append(d);
    }
  }
}

export function highlight(page:HTMLElement,query:string){
  if(!query)return;
  const walker=document.createTreeWalker(page,NodeFilter.SHOW_TEXT);
  const found:Text[]=[];
  let current;
  while((current=walker.nextNode()))if(current.nodeValue?.toLocaleLowerCase("ru").includes(query))found.push(current as Text);
  let left=2000;
  for(const text of found){
    const s=text.data,low=s.toLocaleLowerCase("ru");
    let i=0,at;const f=document.createDocumentFragment();
    while(left>0&&(at=low.indexOf(query,i))!==-1){
      f.append(s.slice(i,at),node("mark","",s.slice(at,at+query.length)));
      i=at+query.length;--left;
    }
    f.append(s.slice(i));text.replaceWith(f);
    if(!left)break;
  }
}
