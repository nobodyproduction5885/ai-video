import type { Bootstrap, MediaStatus, RenderJob } from "./types";

function token(): string {
  const match = /(?:^|&)token=([^&]+)/.exec(location.hash.slice(1));
  if (!match) throw new Error("Workbench launch token is missing.");
  return decodeURIComponent(match[1]);
}
const headers = () => ({
  "Content-Type": "application/json",
  "X-AI-Video-Workbench-Token": token()
});
async function response<T>(request: Promise<Response>): Promise<T> {
  const value = await request;
  const data = await value.json();
  if (!value.ok) throw new Error(data.message ?? data.error ?? `HTTP ${value.status}`);
  return data as T;
}
const binaryHeaders = (filename:string) => ({
  "X-AI-Video-Workbench-Token": token(),
  "X-AI-Video-Filename": encodeURIComponent(filename)
});

async function blobResponse(request: Promise<Response>): Promise<Blob> {
  const value=await request;
  if(!value.ok) throw new Error(`HTTP ${value.status}`);
  return value.blob();
}

export const api = {
  bootstrap: () => response<Bootstrap>(fetch("/api/bootstrap", { headers: headers() })),
  mediaStatus: () => response<MediaStatus>(fetch("/api/media-status", { headers: headers() })),
  openZip: (file: File) => response<Bootstrap>(fetch("/api/open-zip", {
    method: "POST", headers: binaryHeaders(file.name), body: file
  })),
  uploadAsset: (file: File) => response<{path:string;sha256:string;bytes:number;width:number;height:number}>(
    fetch("/api/assets", { method:"POST", headers: binaryHeaders(file.name), body:file })
  ),
  create: (title: string) => response<{document:Record<string,unknown>}>(fetch("/api/new", {
    method: "POST", headers: headers(), body: JSON.stringify({ title })
  })),
  exportZip: (document: object) => blobResponse(fetch("/api/export", {
    method: "POST", headers: headers(), body: JSON.stringify({ document })
  })),
  check: (document: object) => response<Record<string, unknown>>(fetch("/api/check", {
    method: "POST", headers: headers(), body: JSON.stringify({ document })
  })),
  preview: (document: object, scene: number, frame: number) => response<{image:string;scene:number;frame:number}>(
    fetch("/api/preview", { method: "POST", headers: headers(), body: JSON.stringify({ document, scene, frame }) })
  ),
  render: (document: object) => response<{job:string}>(fetch("/api/render", {
    method: "POST", headers: headers(), body: JSON.stringify({ document })
  })),
  job: (id: string) => response<RenderJob>(fetch(`/api/jobs/${id}`, { headers: headers() })),
  video: (id: string) => blobResponse(fetch(`/api/jobs/${id}/video`, { headers: headers() })),
  cancel: (id: string) => response<{cancelled:boolean}>(fetch(`/api/jobs/${id}/cancel`, {
    method: "POST", headers: headers(), body: "{}"
  }))
};
