export type Listing<T> = { items: T[]; next_cursor?: string | null };
export type Project = {
  case_code: string;
  test_name: string;
  verdict: string;
  archive_id?: string;
  ended_at?: string;
  status?: string;
};
export type Submission = {
  cycle_id?: string;
  report_revision?: number;
  wireless_links?: Record<string, {verdict?: string; reason?: string; saved?: string; measurement_id?: string}>;
  report_id?: string;
  report_state?: string;
  report_sha256?: string;
  tester_name?: string;
  report_uploader?: string;
  evidence_state?: string;
  snapshot_count?: number;
  notification?: {state: string};
  release_state?: string;
  overall?: string;
  submission_mode?: "full" | "partial";
  model?: string;
  robot_id?: string;
  id: string;
  status: string;
  source_id: string;
  source_kind: string;
  submitted_at: string;
  revision: number;
  trace_sha256?: string;
  submitted_by: string;
  submitter_name?: string;
  review?: Review | null;
};
export type Review = {
  status: string | null;
  state: string;
  approvers: string[] | null;
  comments: string[] | null;
  applied: boolean | null;
  decided_at?: string;
  approval_url?: string | null;
};
export type Defect = {
  cause?: string;
  row_keys?: string[];
  id: string;
  sn: string;
  state: string;
  phenomenon: string;
  reason?: string;
  disposition?: string;
  owner_dept?: string;
  archive_id?: string;
  row_key?: string;
  history?: Record<string, unknown>[];
  source_kind?: string;
};
export type Unit = {
  simulated?: boolean;
  sn: string;
  model: string;
  order_no?: string;
  robot_id?: string;
  binding_state: string;
  summary_state: string;
  release_state: string;
  source_kind?: string;
  includes_simulated?: boolean;
  last_tested_at?: string;
  latest?: Record<string, Project>;
  projects?: Project[];
  archives?: Submission[];
  defects?: Defect[];
  releases?: {
    id: string;
    decided_at: string;
    approvers: string[];
    basis: { id: string; revision: number }[];
  }[];
};
export type ResultRow = {
  source_archive_id?: string;
  submitter_name?: string;
  submitted_by?: string;
  id: number;
  level: string;
  verdict: string;
  test_name: string;
  case_code: string;
  actual_result: string;
  record_id: string;
  cells: string[];
};
export type Archive = Submission & {
  serial_number: string;
  model: string;
  filename: string;
  rows: ResultRow[];
  effective_rows?: ResultRow[];
  evidence: {
    id: string;
    state: string;
    received_bytes: number;
    bundle_bytes: number;
  }[];
};
export type Dashboard = {
  throughput: number;
  fpy: { completed: number; first_pass: number; rate: number | null };
  pending_review: number;
  pending_release: number;
  online_stations: number;
  project_pass_rates: { case_code: string; passed: number; total: number }[];
  top_defects: { case_code: string; original_id?: string; count: number }[];
  daily_throughput?: { day: string; count: number }[];
  includes_simulated?: boolean;
};
export function queryString(params: Record<string, string>) {
  const q = new URLSearchParams(Object.entries(params).filter(([, v]) => !!v));
  return q.size ? "?" + q : "";
}
export function jsonWrite(method: string, data: unknown) {
  return {
    method,
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": crypto.randomUUID(),
    },
    body: JSON.stringify(data),
  };
}
