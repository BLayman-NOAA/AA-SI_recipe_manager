/** Names for the generated API schema types used across the client. */
import type { Graph } from './graph';
import type { components } from './types';

type Schemas = components['schemas'];

export type Health = Schemas['HealthResponse'];
export type RecipeEntry = Schemas['RecipeEntryModel'];
export type RecipesResponse = Schemas['RecipesResponse'];
export type SessionSummary = Schemas['SessionSummary'];
export type FileRef = Schemas['FileRef'];
export type InputField = Schemas['InputField'];
export type InputSource = InputField['source'];
export type RunConfigBlock = Schemas['RunConfigBlock'];
export type Problem = Schemas['Problem'];
export type Validation = Schemas['ValidationBlock'];
export type FileText = Schemas['FileTextResponse'];
export type SetRunConfigRequest = Schemas['SetRunConfigRequest'];
export type ErrorBody = Schemas['ErrorResponse'];

/** A session document; `graph` is typed by hand in graph.ts. */
export type SessionDocument = Omit<Schemas['SessionResponse'], 'graph'> & {
  graph: Graph;
};

/** A session input value Save writes as the default in the file that declares it. */
export type UnsavedInput = Schemas['UnsavedInput'];

/** The session's input values Save writes. A server older than the page sends no list: none. */
export function unsavedInputs(doc: Pick<SessionDocument, 'inputs'>): UnsavedInput[] {
  return doc.inputs.unsaved ?? [];
}

/** The inputs whose session values Save leaves. A server older than the page sends no list: none. */
export function keptInputs(doc: Pick<SessionDocument, 'inputs'>): string[] {
  return doc.inputs.kept ?? [];
}

/** Whether Save has anything to write: edited files or input values set in the session. */
export function hasUnsaved(doc: Pick<SessionDocument, 'dirty' | 'inputs'>): boolean {
  return doc.dirty.length > 0 || unsavedInputs(doc).length > 0;
}

/**
 * Whether Revert has anything to discard: what Save would write, or session values of
 * inputs the run config also sets, which Save leaves in the session.
 */
export function canRevert(doc: Pick<SessionDocument, 'dirty' | 'inputs'>): boolean {
  return hasUnsaved(doc) || keptInputs(doc).length > 0;
}

/** A response type with its `session` read as a SessionDocument. */
type WithSession<T> = Omit<T, 'session'> & { session: SessionDocument };

export type HistoryEntry = Schemas['HistoryEntryModel'];
export type HistoryBlock = Schemas['HistoryBlock'];
export type DiskConflict = Schemas['DiskConflict'];
export type EditResponse = WithSession<Schemas['EditResponse']>;
export type SyncResponse = WithSession<Schemas['SyncResponse']>;
export type SaveResponse = WithSession<Schemas['SaveResponse']>;
export type SaveAsRequest = Schemas['SaveAsRequest'];
export type SaveAsResult = Schemas['SaveAsResultModel'];
export type Rewrite = Schemas['RewriteModel'];
export type SaveAsResponse = WithSession<Schemas['SaveAsResponse']>;
export type ExportRequest = Schemas['ExportRequest'];
export type ExportFormat = ExportRequest['format'];
export type ExportResult = Schemas['ExportResult'];
export type ExportResponse = Schemas['ExportResponse'];
export type ExportContentResponse = Schemas['ExportContentResponse'];
export type ExportContentRequest = Schemas['ExportContentRequest'];
export type ExportFile = Schemas['ExportFile'];
export type FolderListing = Schemas['FolderListing'];
export type SaveConfigRequest = Schemas['SaveConfigRequest'];
export type SaveConfigResponse = WithSession<Schemas['SaveConfigResponse']>;

/** One op in the catalog served by GET /api/ops (docs/data/ops.json shape). */
export interface OpEntry {
  op: string;
  description: string | null;
  category: string | null;
  experimental: boolean;
  sink: boolean;
  [key: string]: unknown;
}

/** The op catalog served by GET /api/ops. */
export interface OpCatalog {
  schema: number;
  counts: { ops: number; implementations: number; sources_resolved: number };
  categories: string[];
  ops: OpEntry[];
}

/** The server reports run config problems with this prefix and no step. */
export const RUN_CONFIG_PREFIX = 'Run config: ';

export function isRunConfigProblem(problem: Problem): boolean {
  return !problem.step && problem.message.startsWith(RUN_CONFIG_PREFIX);
}

export type RunRecord = Schemas['RunResponse'];
/** The run a start answers, with the files the server reloaded from disk before it. */
export type StartRunResponse = Schemas['StartRunResponse'];
export type RunStatus = RunRecord['status'];
export type RunSummary = Schemas['RunSummary'];
export type StartRunRequest = Schemas['StartRunRequest'];
export type Preview = Schemas['PreviewResponse'];
export type StepPreview = Schemas['StepPreviewModel'];
export type RunLog = Schemas['LogResponse'];
export type LogEntry = Schemas['LogEntry'];

/** Run statuses of a run that has not ended. */
export const ACTIVE_RUN_STATUSES: ReadonlySet<RunStatus> = new Set(['queued', 'starting', 'running']);

export function isActiveRun(run: RunRecord): boolean {
  return ACTIVE_RUN_STATUSES.has(run.status);
}

/** Whether the session may edit a file: an editable session and one of its editable files. */
export function fileEditable(session: Pick<SessionDocument, 'read_only' | 'files'>, path: string): boolean {
  return !session.read_only && session.files.some((file) => file.path === path && file.editable);
}

export type StepArtifacts = Schemas['StepArtifactsResponse'];
export type Artifact = Schemas['ArtifactModel'];
/** One json output of a step read back; `data` is whatever the step returned. */
export type ArtifactJson = Schemas['ArtifactJsonResponse'];
