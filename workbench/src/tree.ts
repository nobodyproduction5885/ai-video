import type { Json } from "./types";

export interface TreeNode { id: string; label: string; path: (string | number)[]; children: TreeNode[]; }

export function projectTree(document: Record<string, Json>): TreeNode[] {
  const nodes: TreeNode[] = [
    {id:"title",label:"Title",path:["title"],children:[]},
    {id:"canvas",label:"Canvas",path:["canvas"],children:[]}
  ];
  const assets = document.assets;
  if (assets && !Array.isArray(assets) && typeof assets === "object") {
    nodes.push({id:"assets",label:`Assets (${Object.keys(assets).length})`,path:["assets"],children:
      Object.keys(assets).sort().map(key=>({id:`asset:${key}`,label:key,path:["assets",key],children:[]}))});
  }
  for (const [key,label] of [["variables","Variables"],["components","Components"],["scene_templates","Scene templates"],["footage","Footage"]] as const) {
    const value=document[key];
    if(value&&typeof value==="object"&&!Array.isArray(value)) nodes.push({
      id:key,label:`${label} (${Object.keys(value).length})`,path:[key],
      children:Object.keys(value).sort().map(name=>({id:`${key}:${name}`,label:name,path:[key,name],children:[]}))
    });
  }
  if(document.audio_timeline) nodes.push({id:"audio_timeline",label:"Audio timeline",path:["audio_timeline"],children:[]});
  const scenes = Array.isArray(document.scenes) ? document.scenes : [];
  nodes.push({id:"scenes",label:`Scenes (${scenes.length})`,path:["scenes"],children:scenes.map((scene,index)=>{
    const object = scene && typeof scene==="object" && !Array.isArray(scene) ? scene as Record<string,Json> : {};
    const label = typeof object.id==="string" ? object.id : `Scene ${index+1}`;
    const layers = Array.isArray(object.layers) ? object.layers : [];
    return {id:`scene:${index}`,label,path:["scenes",index],children:layers.map((layer,li)=>{
      const item=layer&&typeof layer==="object"&&!Array.isArray(layer)?layer as Record<string,Json>:{};
      return {id:`layer:${index}:${li}`,label:typeof item.id==="string"?item.id:`Layer ${li+1}`,path:["scenes",index,"layers",li],children:[]};
    })};
  })});
  return nodes;
}

export function getAt(root: Json, path: (string|number)[]): Json {
  let value: Json = root;
  for (const part of path) {
    if (Array.isArray(value) && typeof part==="number") value=value[part] ?? null;
    else if (value && typeof value==="object" && !Array.isArray(value) && typeof part==="string") value=value[part] ?? null;
    else return null;
  }
  return value;
}
export function setAt(root: Record<string, Json>, path: (string|number)[], replacement: Json): Record<string,Json> {
  const clone=structuredClone(root) as Record<string,Json>;
  let value: any=clone;
  for(let i=0;i<path.length-1;i++) value=value[path[i] as any];
  value[path[path.length-1] as any]=replacement;
  return clone;
}
