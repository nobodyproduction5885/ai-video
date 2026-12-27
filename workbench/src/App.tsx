import { useEffect, useMemo, useState } from "react";
import { api } from "./api";
import { addV2Layer, assetAlias, draftFilename, selectedSceneIndex } from "./draft";
import { getAt, projectTree, setAt, type TreeNode } from "./tree";
import type { Bootstrap, Json, MediaStatus, RenderJob } from "./types";
import "./styles.css";

function Tree({nodes,onPick}:{nodes:TreeNode[];onPick:(n:TreeNode)=>void}) {
  return <ul className="tree">{nodes.map(node=><li key={node.id}><button onClick={()=>onPick(node)}>{node.label}</button>{node.children.length>0&&<Tree nodes={node.children} onPick={onPick}/>}</li>)}</ul>;
}

function ValueEditor({value,onChange,depth=0}:{value:Json;onChange:(value:Json)=>void;depth?:number}) {
  if(typeof value==="boolean") return <input type="checkbox" checked={value} onChange={e=>onChange(e.target.checked)}/>;
  if(typeof value==="number") return <input type="number" value={value} onChange={e=>onChange(Number(e.target.value))}/>;
  if(typeof value==="string") return <textarea value={value} onChange={e=>onChange(e.target.value)}/>;
  if(value===null) return <span className="nullValue">null</span>;
  if(Array.isArray(value)||depth>=3) return <JsonText value={value} onChange={onChange}/>;
  return <div className="properties">{Object.entries(value).map(([key,current])=><label key={key}><span>{key}</span><ValueEditor value={current} depth={depth+1} onChange={next=>onChange({...value,[key]:next})}/></label>)}</div>;
}

function JsonText({value,onChange}:{value:Json;onChange:(value:Json)=>void}) {
  const [text,setText]=useState(()=>JSON.stringify(value,null,2));
  useEffect(()=>setText(JSON.stringify(value,null,2)),[value]);
  return <textarea value={text} onChange={e=>{setText(e.target.value);try{onChange(JSON.parse(e.target.value));}catch{}}}/>;
}

function Timing({value}:{value:Json}) {
  if(!value||typeof value!=="object"||Array.isArray(value)) return null;
  const keys=Array.isArray(value.keyframes)?value.keyframes:[];
  if(value.start===undefined&&value.end===undefined&&keys.length===0&&value.frames===undefined)return null;
  return <section className="timing"><h3>Timing</h3>
    <div className="timingStats">
      {value.frames!==undefined&&<span>frames: {String(value.frames)}</span>}
      {value.start!==undefined&&<span>start: {String(value.start)}</span>}
      {value.end!==undefined&&<span>end: {String(value.end)}</span>}
      {value.easing!==undefined&&<span>easing: {String(value.easing)}</span>}
    </div>
    {keys.length>0&&<table><thead><tr><th>frame</th><th>changes</th></tr></thead><tbody>{keys.map((entry,index)=>{
      const item=entry&&typeof entry==="object"&&!Array.isArray(entry)?entry as Record<string,Json>:{};
      return <tr key={index}><td>{String(item.frame??"")}</td><td>{Object.keys(item).filter(key=>key!=="frame").join(", ")}</td></tr>;
    })}</tbody></table>}
  </section>;
}

export default function App(){
  const [boot,setBoot]=useState<Bootstrap|null>(null);
  const [mediaStatus,setMediaStatus]=useState<MediaStatus|null>(null);
  const [document,setDocument]=useState<Record<string,Json>|null>(null);
  const [selected,setSelected]=useState<TreeNode|null>(null);
  const [message,setMessage]=useState("Loading…");
  const [preview,setPreview]=useState("");
  const [renderVideo,setRenderVideo]=useState("");
  const [scene,setScene]=useState(0);
  const [frame,setFrame]=useState(0);
  const [job,setJob]=useState<RenderJob|null>(null);

  useEffect(()=>{api.bootstrap().then(value=>{setBoot(value);setDocument(value.document);setMessage("Ready");}).catch(e=>setMessage(String(e)));},[]);
  useEffect(()=>{api.mediaStatus().then(setMediaStatus).catch(()=>setMediaStatus({tools_ready:false,errors:["Media readiness unavailable"]}));},[]);
  useEffect(()=>{if(!job||!["queued","running"].includes(job.state))return;const timer=setInterval(()=>api.job(job.id).then(setJob).catch(e=>setMessage(String(e))),500);return()=>clearInterval(timer);},[job]);
  useEffect(()=>{
    if(job?.state!=="completed")return;
    let active=true;
    let url="";
    api.video(job.id).then(blob=>{if(active){url=URL.createObjectURL(blob);setRenderVideo(url);}}).catch(e=>setMessage(String(e)));
    return()=>{active=false;if(url)URL.revokeObjectURL(url);};
  },[job?.id,job?.state]);

  const nodes=useMemo(()=>document?projectTree(document):[],[document]);
  const draftSchema=typeof document?.schema==="string"?document.schema:"unknown";
  const selectedValue=document&&selected?getAt(document,selected.path):null;

  async function download(){
    if(!document)return;
    try{
      await api.check(document);
      const blob=new Blob([JSON.stringify(document,null,2)+"\n"],{type:"application/json"});
      const url=URL.createObjectURL(blob);
      const a=window.document.createElement("a");
      a.href=url;
      a.download=draftFilename(document);
      a.click();
      URL.revokeObjectURL(url);
      setMessage("Validated and prepared JSON download");
    }catch(error){setMessage(String(error));}
  }

  async function downloadZip(){
    if(!document)return;
    try{
      const blob=await api.exportZip(document);
      const url=URL.createObjectURL(blob);
      const a=window.document.createElement("a");
      a.href=url;
      a.download="production.zip";
      a.click();
      URL.revokeObjectURL(url);
      setMessage("Prepared portable production ZIP");
    }catch(error){setMessage(String(error));}
  }

  async function addAsset(file:File){
    if(!document)return;
    try{
      const uploaded=await api.uploadAsset(file);
      const current=document.assets&&typeof document.assets==="object"&&!Array.isArray(document.assets)
        ? document.assets as Record<string,Json> : {};
      const alias=assetAlias(file.name,current);
      setDocument({...document,assets:{...current,[alias]:{type:"image",path:uploaded.path,sha256:uploaded.sha256}}});
      setMessage(`Added asset ${alias} (${uploaded.width}×${uploaded.height}) to this draft`);
    }catch(error){setMessage(String(error));}
  }

  function append(kind:"text"|"rectangle"|"asset"){
    try{
      const assets=document?.assets&&typeof document.assets==="object"&&!Array.isArray(document.assets)
        ? Object.keys(document.assets as Record<string,Json>).sort() : [];
      const next=addV2Layer(document!,selected,kind,kind==="asset"?assets[0]:undefined);
      setDocument(next);
      setMessage(`Added ${kind} layer to scene ${selectedSceneIndex(selected)+1}`);
    }catch(error){setMessage(String(error));}
  }

  if(!boot||!document)return <main className="loading">{message}</main>;

  const scenes=Array.isArray(document.scenes)?document.scenes:[];

  return <main className="shell">
    <header>
      <div><strong>ai-video Workbench</strong><span>{boot.root_name} · {draftSchema}</span><span title={mediaStatus?.errors.join("; ") ?? "Checking media tools"} role="status">{mediaStatus===null?"Media: checking":mediaStatus.tools_ready?"Media: ready":"Media: unavailable"}</span></div>
      <div className="actions">
        <button onClick={()=>api.create("Untitled Workbench production").then(({document:value})=>{setDocument(value as Record<string,Json>);setSelected(null);setPreview("");setRenderVideo("");setJob(null);setMessage("New v2 draft");}).catch(e=>setMessage(String(e)))}>New v2</button>
        <label className="fileButton">Open JSON<input type="file" accept=".json,application/json" onChange={async e=>{const input=e.currentTarget;const file=input.files?.[0];if(!file)return;try{const value=JSON.parse(await file.text());if(!value||typeof value!=="object"||Array.isArray(value))throw new Error("JSON root must be an object");setDocument(value as Record<string,Json>);setSelected(null);setPreview("");setRenderVideo("");setJob(null);setMessage(`Loaded ${file.name} into memory`);}catch(error){setMessage(String(error));}finally{input.value="";}}}/></label>
        <label className="fileButton">Open ZIP<input type="file" accept=".zip,application/zip" onChange={async e=>{const input=e.currentTarget;const file=input.files?.[0];if(!file)return;try{const value=await api.openZip(file);setBoot(value);setDocument(value.document);setSelected(null);setPreview("");setRenderVideo("");setJob(null);setMessage(`Opened ${file.name} from a temporary workspace`);}catch(error){setMessage(String(error));}finally{input.value="";}}}/></label>
        <button onClick={()=>api.check(document).then(()=>setMessage("Validation passed")).catch(e=>setMessage(String(e)))}>Validate</button>
        <button onClick={download}>Download JSON</button>
        <button onClick={downloadZip}>Download ZIP</button>
        <button onClick={()=>{setRenderVideo("");api.render(document).then(({job})=>api.job(job)).then(setJob).catch(e=>setMessage(String(e)));}}>Render</button>
      </div>
    </header>

    <aside>
      <h2>Project</h2>
      {mediaStatus!==null&&!mediaStatus.tools_ready?<section className="mediaRecovery" aria-label="Media setup">
        <strong>Media tools need attention</strong>
        <p>{mediaStatus.errors.join("; ")}</p>
        <p>For the external-media package, follow SETUP.md: select your approved local tools, set AI_VIDEO_MEDIA_CONFIG in the launching terminal, run doctor, then restart Workbench. After repairing the existing configuration file, recheck here.</p>
        <button onClick={()=>{setMediaStatus(null);api.mediaStatus().then(setMediaStatus).catch(()=>setMediaStatus({tools_ready:false,errors:["Media readiness unavailable"]}));}}>Recheck media</button>
      </section>:null}
      <div className="adders">
        <label className="fileButton">+ Asset<input type="file" accept=".png,.jpg,.jpeg,image/png,image/jpeg" onChange={async e=>{const input=e.currentTarget;const file=input.files?.[0];if(file)await addAsset(file);input.value="";}}/></label>
        {draftSchema==="ai-video-project/v2"&&<><button onClick={()=>append("text")}>+ Text</button><button onClick={()=>append("rectangle")}>+ Rectangle</button>{document.assets&&typeof document.assets==="object"&&!Array.isArray(document.assets)&&Object.keys(document.assets).length>0&&<button onClick={()=>append("asset")}>+ Image layer</button>}</>}
      </div>
      <Tree nodes={nodes} onPick={setSelected}/>
    </aside>

    <section className="canvas">
      <div className="preview">{renderVideo?<video src={renderVideo} controls/>:preview?<img src={preview}/>:<div>No preview yet</div>}</div>
      <div className="transport">
        <label>Scene <input type="number" min="0" value={scene} onChange={e=>setScene(Number(e.target.value))}/></label>
        <label>Frame <input type="number" min="0" value={frame} onChange={e=>setFrame(Number(e.target.value))}/></label>
        <button onClick={()=>api.preview(document,scene,frame).then(v=>setPreview(v.image)).catch(e=>setMessage(String(e)))}>Preview</button>
      </div>
      <div className="timeline">{scenes.map((value,index)=>{
        const item=value&&typeof value==="object"&&!Array.isArray(value)?value as Record<string,Json>:{};
        return <button key={index} onClick={()=>{setScene(index);setFrame(0);}}>{typeof item.id==="string"?item.id:`Scene ${index+1}`} · {String(item.frames??"?")}f</button>;
      })}</div>
    </section>

    <aside className="inspector">
      <h2>Inspector</h2>
      {selected?<><h3>{selected.label}</h3><ValueEditor value={selectedValue} onChange={value=>setDocument(setAt(document,selected.path,value))}/><Timing value={selectedValue}/></>:<p>Select a scene, layer, asset or authoring object.</p>}
    </aside>

    <footer>
      <span>{message}</span>
      {job&&<span>Render: {job.state}{job.events.at(-1)?.completed_frames!==undefined?` · ${job.events.at(-1)?.completed_frames}/${job.events.at(-1)?.total_frames}`:""} · {job.output_name}{["queued","running"].includes(job.state)&&<button onClick={()=>api.cancel(job.id).catch(e=>setMessage(String(e)))}>Cancel</button>}</span>}
    </footer>
  </main>;
}
