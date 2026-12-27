import type { Json } from "./types";
import type { TreeNode } from "./tree";

export function selectedSceneIndex(selected:TreeNode|null):number {
  if(!selected)return 0;
  const index=selected.path.indexOf("scenes");
  const value=index>=0?selected.path[index+1]:0;
  return typeof value==="number"?value:0;
}

export function draftFilename(document:Record<string,Json>):"authoring.json"|"project.json" {
  return typeof document.schema==="string" && document.schema.startsWith("ai-video-authoring/")
    ? "authoring.json" : "project.json";
}

export function addV2Layer(
  document:Record<string,Json>,
  selected:TreeNode|null,
  kind:"text"|"rectangle"|"asset",
  assetAlias?: string
):Record<string,Json> {
  if(document.schema!=="ai-video-project/v2"||!Array.isArray(document.scenes)) {
    throw new Error("Add layer is available for resolved v2 drafts.");
  }
  const next=structuredClone(document) as Record<string,Json>;
  const scenes=next.scenes;
  if(!Array.isArray(scenes)||scenes.length===0) throw new Error("Production has no scene.");
  const index=Math.min(selectedSceneIndex(selected),scenes.length-1);
  const scene=scenes[index];
  if(!scene||typeof scene!=="object"||Array.isArray(scene)) throw new Error("Selected scene is invalid.");
  const layers=Array.isArray(scene.layers)?scene.layers:[];
  if(layers.length>=24) throw new Error("Scene already has the maximum 24 layers.");
  const used=new Set(layers.map(layer=>layer&&typeof layer==="object"&&!Array.isArray(layer)&&typeof layer.id==="string"?layer.id:""));
  let suffix=layers.length+1;
  let id=`${kind}-${suffix}`;
  while(used.has(id)){suffix+=1;id=`${kind}-${suffix}`;}
  if(kind==="asset" && (!assetAlias || !document.assets || Array.isArray(document.assets) || typeof document.assets!=="object" || !(assetAlias in document.assets))) {
    throw new Error("Add image layer requires an existing asset alias.");
  }
  const layer:Record<string,Json>=kind==="text"
    ? {
        id,
        source:{type:"text",text:"New text",color:"#FFFFFF",font_size:0.06,align:"left"},
        transform:{x:0.1,y:0.1,width:0.8,height:0.2,opacity:1,rotation:0},
        keyframes:[],
        easing:"linear"
      }
    : kind==="rectangle"
    ? {
        id,
        source:{type:"rectangle",fill:"#44BB88",stroke:"#FFFFFF00",stroke_width:0,radius:0},
        transform:{x:0.25,y:0.25,width:0.5,height:0.5,opacity:1,rotation:0},
        keyframes:[],
        easing:"linear"
      }
    : {
        id,
        source:{type:"asset",asset:assetAlias!,fit:"contain",end_mode:"hold",offset_ticks:0,speed_num:1,speed_den:1},
        transform:{x:0.1,y:0.1,width:0.8,height:0.8,opacity:1,rotation:0},
        keyframes:[],
        easing:"linear"
      };
  scene.layers=[...layers,layer];
  return next;
}

export function assetAlias(filename:string, existing:Record<string,Json>):string {
  const base=filename.replace(/\.[^.]+$/,"").replace(/[^A-Za-z0-9._-]+/g,"-").replace(/^[^A-Za-z0-9]+/,"").slice(0,100) || "asset";
  let candidate=base;
  let suffix=2;
  while(candidate in existing){
    candidate=`${base.slice(0,Math.max(1,96-String(suffix).length))}-${suffix}`;
    suffix+=1;
  }
  return candidate;
}
