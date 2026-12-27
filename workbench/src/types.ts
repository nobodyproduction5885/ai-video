export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

export interface Bootstrap {
  schema: "ai-video-workbench-bootstrap/v1";
  mode: "authoring" | "production";
  root_name: string;
  document: Record<string, Json>;
  integration: Record<string, Json>;
  authoring_v4_schema: Record<string, Json>;
  production_v2_schema: Record<string, Json>;
  source_mutation: false;
}
export interface MediaStatus {
  tools_ready: boolean;
  errors: string[];
  media_selection?: { mode: string; sha256?: Record<string, string> };
}
export interface ProgressEvent {
  schema: "ai-video-progress/v1";
  sequence: number;
  operation: string;
  stage: string;
  completed_frames?: number;
  total_frames?: number;
  error_type?: string;
}
export interface RenderJob {
  id: string;
  state: "queued" | "running" | "completed" | "failed" | "cancelled";
  events: ProgressEvent[];
  output_name: string;
  result?: Record<string, Json>;
  error?: string;
}
