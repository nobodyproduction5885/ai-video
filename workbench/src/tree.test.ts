import { describe, expect, it } from "vitest";
import { addV2Layer, assetAlias, draftFilename } from "./draft";
import { getAt, projectTree, setAt } from "./tree";

describe("workbench draft helpers", () => {
  it("projects scene/layer identities without inventing renderer state", () => {
    const value:any={assets:{logo:{type:"still"}},scenes:[{id:"intro",layers:[{id:"title"}]}]};
    const nodes=projectTree(value);
    expect(nodes.find(node=>node.id==="assets")?.label).toBe("Assets (1)");
    expect(nodes.find(node=>node.id==="scenes")?.children[0].children[0].label).toBe("title");
  });

  it("updates an immutable draft path", () => {
    const original:any={scenes:[{id:"a",frames:10}]};
    const next=setAt(original,["scenes",0,"frames"],20);
    expect(getAt(next,["scenes",0,"frames"])).toBe(20);
    expect(getAt(original,["scenes",0,"frames"])).toBe(10);
  });

  it("adds engine-valid common v2 layer shapes without mutating the draft", () => {
    const original:any={
      schema:"ai-video-project/v2",
      title:"Draft",
      canvas:{width:640,height:360,fps:24},
      assets:{},
      scenes:[{id:"scene",frames:120,background:"#000000",layers:[],caption:""}]
    };
    const text=addV2Layer(original,null,"text");
    const rectangle=addV2Layer(text,null,"rectangle");
    const withAsset={...rectangle,assets:{photo:{type:"image",path:"assets/photo.png",sha256:"0".repeat(64)}}};
    const image=addV2Layer(withAsset,null,"asset","photo");
    expect((original.scenes[0].layers as any[]).length).toBe(0);
    expect((image.scenes as any[])[0].layers.map((layer:any)=>layer.source.type)).toEqual(["text","rectangle","asset"]);
    expect((image.scenes as any[])[0].layers[2].source.asset).toBe("photo");
    expect(draftFilename(image)).toBe("project.json");
  });

  it("derives bounded unique asset aliases", () => {
    expect(assetAlias("My Photo.png",{})).toBe("My-Photo");
    expect(assetAlias("My Photo.png",{"My-Photo":null})).toBe("My-Photo-2");
  });

  it("uses authoring filename only for authoring schemas", () => {
    expect(draftFilename({schema:"ai-video-authoring/v4"} as any)).toBe("authoring.json");
    expect(draftFilename({schema:"ai-video-project/v2"} as any)).toBe("project.json");
  });
});
