import { QueryClientProvider, type QueryClient } from '@tanstack/react-query';
import { act, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { EditResponse, ExportRequest, ExportResult, SaveAsResult, SessionDocument } from '../src/api/models';
import {
  applyEdit,
  queryKeys,
  STALE_VERSION_MESSAGE,
  useEdit,
  useRedo,
  useStartRun,
  useSync,
  useUndo,
} from '../src/api/queries';
import { EXPORT_FORMATS, ExportDialog, PREVIEW_DELAY_MS, unsavedNote } from '../src/editing/ExportDialog';
import { historyLabel, setCheckpoint, setParam } from '../src/editing/operations';
import { defaultSaveAsPath, rehashText, SaveAsDialog } from '../src/editing/SaveAsDialog';
import { SaveDialog } from '../src/editing/SaveDialog';
import { REVOKE_DELAY_MS } from '../src/editing/saveLocal';
import { useEditingStore } from '../src/editing/store';
import { RUN_ALL } from '../src/runs/intent';
import { useSessionStore } from '../src/state/session';
import {
  apiErrorResponse,
  editableSession,
  makePreview,
  makeSession,
  mockApi,
  previewStep,
  renderWithClient,
  testQueryClient,
} from './helpers';

const SID = makeSession().id;
const BASE = `/api/sessions/${SID}`;
const RUN_ALL_KEY = queryKeys.preview(SID, [], false, false, []);

function wrapperFor(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

function editResponse(session: SessionDocument, changedHashes: string[] | null = ['leaf_add', 'total']): EditResponse {
  return {
    session,
    changed: true,
    changed_hashes: changedHashes,
    entries: [
      {
        seq: 1,
        time: '2026-10-29T12:00:00Z',
        op: setParam('leaf_add', 'k', 7) as unknown as Record<string, unknown>,
        inverse: setParam('leaf_add', 'k', 1) as unknown as Record<string, unknown>,
        documents: ['sub/leaf.yaml'],
      },
    ],
  };
}

/** A client holding the session at a version, a file text and a run all preview. */
function clientWithSession(session = editableSession({ version: 4 })): QueryClient {
  const client = testQueryClient();
  client.setQueryData(queryKeys.session(SID), session);
  client.setQueryData(queryKeys.file(SID, 'sub/leaf.yaml'), { path: 'sub/leaf.yaml', text: 'k: 1\n' });
  client.setQueryData(
    RUN_ALL_KEY,
    makePreview([
      previewStep('seed', { held_by: ['user'] }),
      previewStep('chain_inc'),
      previewStep('leaf_add', { held_by: ['survey'] }),
      previewStep('total'),
    ]),
  );
  return client;
}

function bodyOf(fetchMock: ReturnType<typeof mockApi>, key: string): unknown {
  const call = fetchMock.mock.calls.find(([url, init]) => `${init?.method ?? 'GET'} ${url}` === key);
  return call ? JSON.parse(String(call[1]?.body)) : undefined;
}

beforeEach(() => {
  useEditingStore.getState().reset();
  useSessionStore.getState().setSid(SID);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('operations', () => {
  it('build the wire shape the server reads', () => {
    expect(JSON.stringify(setParam('leaf_add', 'k', 7))).toBe(
      '{"kind":"set_param","step":"leaf_add","name":"k","value":7,"path":[],"position":null}',
    );
    expect(setCheckpoint('total', null)).toEqual({ kind: 'set_checkpoint', step: 'total', value: null, position: null });
  });

  it('label the history items', () => {
    expect(historyLabel('Undo', 'set_param')).toBe('Undo parameter change');
    expect(historyLabel('Redo', 'something_new')).toBe('Redo something new');
    expect(historyLabel('Undo', null)).toBe('Undo');
  });
});

describe('useEdit', () => {
  it('posts the operations with the session version and takes the answer', async () => {
    const client = clientWithSession();
    useEditingStore.getState().setError('an old failure');
    const after = editableSession({ version: 5, dirty: ['sub/leaf.yaml'] });
    const fetchMock = mockApi({ [`POST ${BASE}/edits`]: editResponse(after, ['total']) });
    const { result } = renderHook(() => useEdit(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync([setParam('leaf_add', 'k', 7)]));

    const call = fetchMock.mock.calls[0];
    expect(call[0]).toBe(`${BASE}/edits`);
    expect(call[1]?.body).toBe(
      '{"operations":[{"kind":"set_param","step":"leaf_add","name":"k","value":7,"path":[],"position":null}],"version":4}',
    );
    const session = client.getQueryData<SessionDocument>(queryKeys.session(SID))!;
    expect(session.version).toBe(5);
    expect(session.dirty).toEqual(['sub/leaf.yaml']);
    expect(client.getQueryState(RUN_ALL_KEY)?.isInvalidated).toBe(true);
    expect(client.getQueryState(queryKeys.file(SID, 'sub/leaf.yaml'))?.isInvalidated).toBe(true);
    expect(useEditingStore.getState().error).toBeNull();
    // total is not survey backed, so no warning.
    expect(useEditingStore.getState().surveyWarning).toBeNull();
  });

  it('opens the survey warning when a survey backed step changes hash', async () => {
    const client = clientWithSession();
    mockApi({ [`POST ${BASE}/edits`]: editResponse(editableSession({ version: 5 }), ['leaf_add', 'total']) });
    const { result } = renderHook(() => useEdit(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync([setParam('leaf_add', 'k', 7)]));

    expect(useEditingStore.getState().surveyWarning).toEqual({ changedHashes: ['leaf_add', 'total'], lost: ['leaf_add'] });
  });

  it('refetches the session on a 409 StaleVersion and says the edit was not applied', async () => {
    const client = clientWithSession();
    mockApi({
      [`POST ${BASE}/edits`]: () => apiErrorResponse(409, 'StaleVersion', 'The session is at version 6.', { version: 6 }),
    });
    const { result } = renderHook(() => useEdit(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync([setParam('leaf_add', 'k', 7)]).catch(() => {}));

    expect(useEditingStore.getState().error).toBe(STALE_VERSION_MESSAGE);
    expect(client.getQueryState(queryKeys.session(SID))?.isInvalidated).toBe(true);
    expect(client.getQueryState(RUN_ALL_KEY)?.isInvalidated).toBe(false);
  });

  it('leaves other errors to the caller', async () => {
    const client = clientWithSession();
    mockApi({
      [`POST ${BASE}/edits`]: () =>
        apiErrorResponse(422, 'EditRejected', 'k must be a number.', { problems: ['k must be a number.'] }),
    });
    const { result } = renderHook(() => useEdit(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync([setParam('leaf_add', 'k', 'x')]).catch(() => {}));

    await waitFor(() => expect(result.current.error?.message).toBe('k must be a number.'));
    expect(useEditingStore.getState().error).toBeNull();
    // A refused single operation leaves the session's version as it was.
    expect(client.getQueryState(queryKeys.session(SID))?.isInvalidated).toBe(false);
  });

  it('takes the answer for a session left without opening its warning in the open one', async () => {
    const client = clientWithSession();
    useEditingStore.getState().setError('a failure in the open session');
    useSessionStore.getState().setSid('another-session');
    mockApi({ [`POST ${BASE}/edits`]: editResponse(editableSession({ version: 5 }), ['leaf_add', 'total']) });
    const { result } = renderHook(() => useEdit(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync([setParam('leaf_add', 'k', 7)]));

    expect(client.getQueryData<SessionDocument>(queryKeys.session(SID))?.version).toBe(5);
    expect(useEditingStore.getState().surveyWarning).toBeNull();
    expect(useEditingStore.getState().error).toBe('a failure in the open session');
  });
});

describe('applyEdit', () => {
  it('returns the answer and takes it', async () => {
    const client = clientWithSession();
    mockApi({ [`POST ${BASE}/edits`]: editResponse(editableSession({ version: 5 }), ['total']) });
    const response = await applyEdit(client, SID, [setCheckpoint('total', 'always')]);
    expect(response?.changed).toBe(true);
    expect(client.getQueryData<SessionDocument>(queryKeys.session(SID))?.version).toBe(5);
  });

  it('shows any failure in the status bar', async () => {
    const client = clientWithSession();
    mockApi({
      [`POST ${BASE}/edits`]: () =>
        apiErrorResponse(422, 'EditRejected', 'collect needs total checkpointed.', { problems: ['collect needs it'] }),
    });
    expect(await applyEdit(client, SID, [setCheckpoint('total', null)])).toBeNull();
    expect(useEditingStore.getState().error).toBe('collect needs total checkpointed.');
  });
});

describe('useUndo and useRedo', () => {
  it('send the version and take the answer', async () => {
    const client = clientWithSession();
    const after = editableSession({ version: 5 });
    const fetchMock = mockApi({ [`POST ${BASE}/undo`]: editResponse(after) });
    const { result } = renderHook(() => useUndo(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync());

    expect(bodyOf(fetchMock, `POST ${BASE}/undo`)).toEqual({ version: 4 });
    expect(client.getQueryData<SessionDocument>(queryKeys.session(SID))?.version).toBe(5);
    expect(client.getQueryState(RUN_ALL_KEY)?.isInvalidated).toBe(true);
  });

  it('show a failure in the status bar', async () => {
    const client = clientWithSession();
    mockApi({ [`POST ${BASE}/redo`]: () => apiErrorResponse(400, 'WorkspaceError', 'Nothing to redo.') });
    const { result } = renderHook(() => useRedo(SID), { wrapper: wrapperFor(client) });

    await act(() => result.current.mutateAsync().catch(() => {}));

    expect(useEditingStore.getState().error).toBe('Nothing to redo.');
  });
});

describe('useSync', () => {
  async function sync(session: SessionDocument, reloaded: string[]) {
    const client = clientWithSession();
    mockApi({ [`POST ${BASE}/sync`]: { session, reloaded, conflicts: [], entries: [] } });
    const { result } = renderHook(() => useSync(SID), { wrapper: wrapperFor(client) });
    await act(() => result.current.mutateAsync());
    return client;
  }

  it('keeps the file texts when nothing changed', async () => {
    const client = await sync(editableSession({ version: 4 }), []);
    expect(client.getQueryState(queryKeys.file(SID, 'sub/leaf.yaml'))?.isInvalidated).toBe(false);
    expect(client.getQueryState(RUN_ALL_KEY)?.isInvalidated).toBe(false);
  });

  it('refetches them after a reload, its own or one the server made before a run', async () => {
    const reloaded = await sync(editableSession({ version: 5 }), ['sub/leaf.yaml']);
    expect(reloaded.getQueryState(queryKeys.file(SID, 'sub/leaf.yaml'))?.isInvalidated).toBe(true);
    const newer = await sync(editableSession({ version: 6 }), []);
    expect(newer.getQueryState(queryKeys.file(SID, 'sub/leaf.yaml'))?.isInvalidated).toBe(true);
    expect(newer.getQueryData<SessionDocument>(queryKeys.session(SID))?.version).toBe(6);
  });
});

describe('SaveDialog', () => {
  const dirty = editableSession({ version: 4, dirty: ['sub/leaf.yaml'] });

  it('lists the edited files and saves them', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/save`]: { session: editableSession({ version: 5 }), written: ['C:/recipes/sub/leaf.yaml'] },
    });
    const { client } = renderWithClient(<SaveDialog session={dirty} onClose={onClose} />, clientWithSession(dirty));

    const dialog = screen.getByRole('dialog', { name: 'Save' });
    expect(within(dialog).getByText('sub/leaf.yaml')).toBeInTheDocument();
    expect(within(dialog).getByText('C:/recipes/sub/leaf.yaml')).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        'Save writes these files on disk. Other recipes and people that use them get the change.',
      ),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(bodyOf(fetchMock, `POST ${BASE}/save`)).toEqual({ overwrite: false });
    expect(useEditingStore.getState().notice).toBe('Saved 1 file');
    expect(client.getQueryData<SessionDocument>(queryKeys.session(SID))?.dirty).toEqual([]);
  });

  it('lists a value the run config sets as staying in the session', () => {
    const kept = editableSession({
      version: 4,
      inputs: { ...editableSession().inputs, kept: ['n'] },
    });
    renderWithClient(<SaveDialog session={kept} onClose={() => {}} />, clientWithSession(kept));
    const dialog = screen.getByRole('dialog', { name: 'Save' });
    expect(within(dialog).getByText('Nothing is unsaved.')).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        'Save leaves n in this session: the run config file sets it, the recipe declares it required, or the session does not edit the file that declares it.',
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled();
  });

  it('offers Overwrite on a 409 ChangedOnDisk', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    let first = true;
    const fetchMock = mockApi({
      [`POST ${BASE}/save`]: () => {
        if (!first) return { session: editableSession({ version: 6 }), written: ['C:/recipes/sub/leaf.yaml'] };
        first = false;
        return apiErrorResponse(409, 'ChangedOnDisk', 'Changed on disk.', { paths: ['C:/recipes/sub/leaf.yaml'] });
      },
    });
    renderWithClient(<SaveDialog session={dirty} onClose={onClose} />, clientWithSession(dirty));

    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('These files changed on disk since the session read them:')).toBeInTheDocument();
    expect(screen.getByText('sub/leaf.yaml')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Overwrite' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const bodies = fetchMock.mock.calls
      .filter(([url]) => url === `${BASE}/save`)
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies).toEqual([{ overwrite: false }, { overwrite: true }]);
  });

  it('reloads the changed files from disk instead', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/save`]: () =>
        apiErrorResponse(409, 'ChangedOnDisk', 'Changed on disk.', { paths: ['C:/recipes/sub/leaf.yaml'] }),
      [`POST ${BASE}/reload`]: editResponse(editableSession({ version: 5 })),
    });
    renderWithClient(<SaveDialog session={dirty} onClose={onClose} />, clientWithSession(dirty));

    await user.click(screen.getByRole('button', { name: 'Save' }));
    await user.click(await screen.findByRole('button', { name: 'Reload from disk' }));

    expect(onClose).toHaveBeenCalled();
    await waitFor(() => expect(bodyOf(fetchMock, `POST ${BASE}/reload`)).toEqual({ files: ['sub/leaf.yaml'], version: 4 }));
  });

  it('cancels without saving', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({});
    renderWithClient(<SaveDialog session={dirty} onClose={onClose} />, clientWithSession(dirty));
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).toHaveBeenCalled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toEqual([]);
  });
});

describe('SaveAsDialog', () => {
  const session = editableSession({ version: 4 });
  const dryRun: SaveAsResult = {
    root: 'C:/elsewhere/with_sub_copy.yaml',
    written: ['C:/elsewhere/with_sub_copy.yaml', 'C:/elsewhere/sub/chain.yaml', 'C:/elsewhere/sub/leaf.yaml'],
    rewrites: {
      'with_sub_copy.yaml': [{ where: 'steps.seed.params.path', old: './data', new: '../recipes/data', absolute: false }],
    },
    absolute: ['C:/data/raw'],
    config: 'C:/elsewhere/with_sub_copy.config.yaml',
    rehashed: ['seed', 'chain_inc', 'leaf_add', 'total'],
    existing: [],
    dry_run: true,
  };

  it('says the session values go into the saved recipe', () => {
    const value = { name: 'n', document: 'with_sub.yaml', default: 3, value: 4 };
    const valued = editableSession({ version: 4, inputs: { ...session.inputs, unsaved: [value] } });
    mockApi({ [`POST ${BASE}/save-as`]: { session: valued, result: dryRun } });
    renderWithClient(<SaveAsDialog session={valued} onClose={() => {}} />, clientWithSession(valued));
    expect(
      screen.getByText('Input values changed in this session, written as defaults into the saved recipe:'),
    ).toBeInTheDocument();
    expect(screen.getByRole('list', { name: 'Values to save' })).toHaveTextContent('n: 3 to 4');
  });

  it('offers a copy beside the original', () => {
    expect(defaultSaveAsPath('C:/recipes/with_sub.yaml')).toBe('C:/recipes/with_sub_copy.yaml');
    expect(rehashText([], 4)).toBe('All steps hash as in the original.');
    expect(rehashText(['seed'], 4)).toBe('1 of 4 steps hash differently from the original and start a new cache: seed.');
  });

  it('previews the rewrites, the rehashed steps and the survey hits', async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({ [`POST ${BASE}/save-as`]: { session, result: dryRun } });
    renderWithClient(<SaveAsDialog session={session} onClose={() => {}} />, clientWithSession(session));

    const path = screen.getByRole('textbox', { name: 'Save As path' });
    expect(path).toHaveValue('C:/recipes/with_sub_copy.yaml');
    expect(screen.getByText('Beside the original, edited sub-recipes are written in place.')).toBeInTheDocument();
    const keep = screen.getByRole('checkbox', { name: /Keep relative paths/ });
    expect(keep).toBeDisabled();
    await user.clear(path);
    await user.type(path, 'C:/elsewhere/with_sub_copy.yaml');
    expect(screen.getByText('The copy runs from its own folder.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Preview' }));

    expect(await screen.findByText('steps.seed.params.path')).toBeInTheDocument();
    expect(screen.getByText('../recipes/data')).toBeInTheDocument();
    expect(screen.getByText('The run config is copied to C:/elsewhere/with_sub_copy.config.yaml.')).toBeInTheDocument();
    expect(screen.getByText('Absolute paths the copy keeps as written: C:/data/raw.')).toBeInTheDocument();
    expect(
      screen.getByText(
        '4 of 4 steps hash differently from the original and start a new cache: seed, chain_inc, leaf_add, total.',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText('1 survey backed step among them would be recomputed in your user cache: leaf_add.'),
    ).toBeInTheDocument();
    expect(keep).toBeEnabled();
    expect(bodyOf(fetchMock, `POST ${BASE}/save-as`)).toEqual({
      path: 'C:/elsewhere/with_sub_copy.yaml',
      keep_paths: false,
      copy_config: true,
      overwrite: false,
      dry_run: true,
    });
  });

  it('ticks Overwrite on a 409 TargetExists and saves when asked again', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const saved = { ...dryRun, root: 'C:/recipes/with_sub_copy.yaml', dry_run: false };
    const fetchMock = mockApi({
      [`POST ${BASE}/save-as`]: (init: RequestInit | undefined) => {
        const body = JSON.parse(String(init?.body));
        if (!body.overwrite) {
          return apiErrorResponse(409, 'TargetExists', 'Exists.', { paths: ['C:/recipes/with_sub_copy.yaml'] });
        }
        return { session, result: saved };
      },
      'GET /api/sessions': [],
      'GET /api/recipes': { roots: [], recipes: [] },
    });
    renderWithClient(<SaveAsDialog session={session} onClose={onClose} />, clientWithSession(session));

    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('Would replace: C:/recipes/with_sub_copy.yaml.')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Overwrite' })).toBeChecked();
    expect(onClose).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const bodies = fetchMock.mock.calls
      .filter(([url]) => url === `${BASE}/save-as`)
      .map(([, init]) => JSON.parse(String(init?.body)).overwrite);
    expect(bodies).toEqual([false, true]);
    expect(useEditingStore.getState().notice).toBe('Saved as C:/recipes/with_sub_copy.yaml');
  });

  it('asks again before overwriting once the path changes', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/save-as`]: (init: RequestInit | undefined) => {
        const body = JSON.parse(String(init?.body));
        if (!body.overwrite) return apiErrorResponse(409, 'TargetExists', 'Exists.', { paths: [body.path] });
        return { session, result: { ...dryRun, root: body.path, dry_run: false } };
      },
      'GET /api/sessions': [],
      'GET /api/recipes': { roots: [], recipes: [] },
    });
    renderWithClient(<SaveAsDialog session={session} onClose={onClose} />, clientWithSession(session));

    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('Would replace: C:/recipes/with_sub_copy.yaml.')).toBeInTheDocument();
    const path = screen.getByRole('textbox', { name: 'Save As path' });
    await user.clear(path);
    await user.type(path, 'C:/recipes/other.yaml');
    expect(screen.queryByRole('checkbox', { name: 'Overwrite' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByText('Would replace: C:/recipes/other.yaml.')).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    const bodies = fetchMock.mock.calls
      .filter(([url]) => url === `${BASE}/save-as`)
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies.map((body) => [body.path, body.overwrite])).toEqual([
      ['C:/recipes/with_sub_copy.yaml', false],
      ['C:/recipes/other.yaml', false],
    ]);
  });

  it("turns Save off for the recipe's own file, and shows the server's refusal inline", async () => {
    const user = userEvent.setup();
    mockApi({
      [`POST ${BASE}/save-as`]: () =>
        apiErrorResponse(400, 'WorkspaceError', "'WITH_SUB.yaml' is the recipe's own file; use Save."),
    });
    renderWithClient(<SaveAsDialog session={session} onClose={() => {}} />, clientWithSession(session));

    const path = screen.getByRole('textbox', { name: 'Save As path' });
    await user.clear(path);
    await user.type(path, 'C:\\recipes\\with_sub.yaml');
    expect(screen.getByText("'with_sub.yaml' is the recipe's own file; use Save.")).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Preview' })).toBeDisabled();

    await user.clear(path);
    await user.type(path, 'C:/recipes/WITH_SUB.yaml');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText("'WITH_SUB.yaml' is the recipe's own file; use Save.")).toBeInTheDocument();
    expect(screen.getByRole('dialog', { name: 'Save As' })).toBeInTheDocument();
  });
});

describe('ExportDialog', () => {
  it('says which unsaved state the export carries', () => {
    const clean = editableSession();
    const value = { name: 'n', document: 'with_sub.yaml', default: 3, value: 4 };
    expect(unsavedNote(clean)).toBeNull();
    expect(unsavedNote({ ...clean, dirty: ['sub/leaf.yaml'] })).toBe('The export includes the unsaved edits.');
    expect(unsavedNote({ ...clean, inputs: { ...clean.inputs, kept: ['n'] } })).toBe(
      'The export includes the input values set in this session.',
    );
    expect(unsavedNote({ dirty: ['sub/leaf.yaml'], inputs: { ...clean.inputs, unsaved: [value] } })).toBe(
      'The export includes the unsaved edits and the input values set in this session.',
    );
  });

  const session = editableSession({ version: 4 });
  const NOTEBOOK = 'C:/recipes/stage9_pipeline.ipynb';
  const FOLDER = 'C:/recipes/echodataflow_out/stage9_pipeline';

  /** A dry run or export answer for a request body, written where the body says. */
  function answer(body: ExportRequest, extra: Partial<ExportResult> = {}): { result: ExportResult } {
    const target = body.path ?? (body.format === 'echodataflow' ? FOLDER : NOTEBOOK);
    const written = body.format === 'echodataflow' ? [`${target}/flows_stage9_pipeline.py`, `${target}/README.md`] : [target];
    return { result: { format: body.format, target, written, existing: [], unsaved: false, ...extra } };
  }

  const serverChoice = () => screen.getByRole('radio', { name: /^The server/ });
  const localChoice = () => screen.getByRole('radio', { name: /^This computer/ });
  const saveButton = () => screen.getByRole('button', { name: 'Save…' });

  function exportBodies(fetchMock: ReturnType<typeof mockApi>): ExportRequest[] {
    return fetchMock.mock.calls
      .filter(([url]) => url === `${BASE}/export`)
      .map(([, init]) => JSON.parse(String(init?.body)));
  }

  it('waits for a destination, and nothing is asked of the server until one is chosen', async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
    });
    renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    expect(serverChoice()).not.toBeChecked();
    expect(localChoice()).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Export' })).toBeDisabled();
    expect(screen.queryByRole('textbox', { name: 'Export path' })).toBeNull();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(exportBodies(fetchMock)).toHaveLength(0);

    await user.click(serverChoice());
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Export path' })).toHaveValue(NOTEBOOK));
    expect(screen.getByRole('button', { name: 'Export' })).toBeEnabled();

    await user.click(localChoice());
    expect(screen.queryByRole('textbox', { name: 'Export path' })).toBeNull();
    expect(screen.queryByText('Files to write')).toBeNull();
    expect(screen.getByRole('button', { name: 'Download' })).toBeEnabled();
  });

  it('prefills the path from a dry run with no path and lists the files', async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) =>
        answer(JSON.parse(String(init?.body)), { unsaved: true }),
    });
    const edited = { ...session, dirty: ['sub/leaf.yaml'] };
    renderWithClient(<ExportDialog session={edited} onClose={() => {}} />, clientWithSession(edited));
    await user.click(serverChoice());

    const path = screen.getByRole('textbox', { name: 'Export path' });
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));
    expect(screen.getByRole('radio', { name: 'Jupyter notebook' })).toBeChecked();
    expect(screen.getByText(EXPORT_FORMATS[0].note)).toBeInTheDocument();
    expect(screen.getByText(NOTEBOOK, { selector: 'li' })).toBeInTheDocument();
    expect(screen.getByText('The export includes the unsaved edits.')).toBeInTheDocument();
    expect(exportBodies(fetchMock)[0]).toEqual({ format: 'notebook', path: null, overwrite: false, dry_run: true, include_tracker: false });
  });

  it('offers the tracker for a notebook only, off by default, and sends it when ticked', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
    });
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    const options = screen.getByRole('group', { name: 'Notebook options' });
    const tracker = within(options).getByRole('checkbox', { name: 'Include the tracker' });
    expect(tracker).not.toBeChecked();

    await user.click(screen.getByRole('radio', { name: 'Python script' }));
    expect(screen.queryByRole('group', { name: 'Notebook options' })).toBeNull();
    await user.click(screen.getByRole('radio', { name: 'Jupyter notebook' }));
    await user.click(screen.getByRole('checkbox', { name: 'Include the tracker' }));
    await user.click(serverChoice());
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Export path' })).toHaveValue(NOTEBOOK));
    await user.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(exportBodies(fetchMock).filter((body) => !body.dry_run)).toEqual([
      { format: 'notebook', path: NOTEBOOK, overwrite: false, dry_run: false, include_tracker: true },
    ]);
  });

  it('refetches the default on a format change, and keeps a typed path', async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
    });
    renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    await user.click(serverChoice());
    const path = screen.getByRole('textbox', { name: 'Export path' });
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));

    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));
    await waitFor(() => expect(path).toHaveValue(FOLDER));
    expect(screen.getByText(/runs the recipe once, end to end/)).toBeInTheDocument();
    expect(screen.getByText(`${FOLDER}/README.md`)).toBeInTheDocument();
    expect(exportBodies(fetchMock).at(-1)).toMatchObject({ format: 'echodataflow', path: null, dry_run: true });

    await user.clear(path);
    await user.type(path, 'C:/recipes/mine.py');
    expect(screen.queryByText('Files to write')).toBeNull();
    await user.click(screen.getByRole('radio', { name: 'Python script' }));
    expect(path).toHaveValue('C:/recipes/mine.py');
    expect(screen.queryByRole('button', { name: 'Preview' })).toBeNull();

    // The typed path is previewed by itself, once, a moment after the typing stops.
    expect(await screen.findByText('C:/recipes/mine.py', { selector: 'li' })).toBeInTheDocument();
    expect(exportBodies(fetchMock).filter((body) => body.path !== null)).toHaveLength(1);
    expect(exportBodies(fetchMock).at(-1)).toEqual({
      format: 'script',
      path: 'C:/recipes/mine.py',
      overwrite: false,
      dry_run: true,
      include_tracker: false,
    });
  });

  it('ticks Overwrite on a 409 TargetExists, exports when asked again and sets the notice', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => {
        const body = JSON.parse(String(init?.body)) as ExportRequest;
        if (!body.dry_run && !body.overwrite) {
          return apiErrorResponse(409, 'TargetExists', 'Exists.', { paths: [NOTEBOOK] });
        }
        return answer(body);
      },
    });
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(serverChoice());
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Export path' })).toHaveValue(NOTEBOOK));

    await user.click(screen.getByRole('button', { name: 'Export' }));
    expect(await screen.findByText(`Would replace: ${NOTEBOOK}.`)).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Overwrite' })).toBeChecked();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.queryByText('Exists.')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const real = exportBodies(fetchMock).filter((body) => !body.dry_run);
    expect(real.map((body) => [body.path, body.overwrite])).toEqual([
      [NOTEBOOK, false],
      [NOTEBOOK, true],
    ]);
    expect(useEditingStore.getState().notice).toBe(`Exported to ${NOTEBOOK}`);
  });

  it('exports a path typed a moment ago without a preview taking the answer', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
    });
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(serverChoice());
    const path = screen.getByRole('textbox', { name: 'Export path' });
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));

    await user.clear(path);
    await user.type(path, 'C:/recipes/mine.ipynb');
    await user.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(useEditingStore.getState().notice).toBe('Exported to C:/recipes/mine.ipynb');
    await new Promise((resolve) => setTimeout(resolve, PREVIEW_DELAY_MS + 100));
    expect(exportBodies(fetchMock).filter((body) => body.path !== null && body.dry_run)).toHaveLength(0);
  });

  it('previews again when the tracker is ticked', async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
    });
    renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    await user.click(serverChoice());
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Export path' })).toHaveValue(NOTEBOOK));
    expect(exportBodies(fetchMock)).toHaveLength(1);

    await user.click(screen.getByRole('checkbox', { name: 'Include the tracker' }));

    await waitFor(() => expect(exportBodies(fetchMock)).toHaveLength(2));
    expect(exportBodies(fetchMock)[1]).toEqual({
      format: 'notebook',
      path: null,
      overwrite: false,
      dry_run: true,
      include_tracker: true,
    });
  });

  it('holds what an export was asked with while it is writing, and takes its answer', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    /** Answers the export that is writing: as a file in the way first, then as written. */
    let settle = () => {};
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => {
        const body = JSON.parse(String(init?.body)) as ExportRequest;
        if (body.dry_run) return answer(body);
        return new Promise((resolve) => {
          settle = () =>
            resolve(body.overwrite ? answer(body) : apiErrorResponse(409, 'TargetExists', 'Exists.', { paths: [NOTEBOOK] }));
        });
      },
    });
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(serverChoice());
    const path = screen.getByRole('textbox', { name: 'Export path' });
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));
    const script = screen.getByRole('radio', { name: 'Python script' });
    const held = () => [
      script,
      screen.getByRole('checkbox', { name: 'Include the tracker' }),
      serverChoice(),
      localChoice(),
      path,
      screen.getByRole('button', { name: 'Browse' }),
    ];
    const real = () => exportBodies(fetchMock).filter((body) => !body.dry_run);

    // The dry run preview before it left them on; a failed export gives them back.
    for (const control of held()) expect(control).toBeEnabled();
    await user.click(screen.getByRole('button', { name: 'Export' }));
    await waitFor(() => expect(real()).toHaveLength(1));
    for (const control of held()) expect(control).toBeDisabled();
    settle();
    expect(await screen.findByText(`Would replace: ${NOTEBOOK}.`)).toBeInTheDocument();
    for (const control of held()) expect(control).toBeEnabled();

    await user.click(screen.getByRole('button', { name: 'Export' }));
    await waitFor(() => expect(real()).toHaveLength(2));
    await user.click(script);
    expect(script).not.toBeChecked();
    expect(screen.getByRole('radio', { name: 'Jupyter notebook' })).toBeChecked();
    expect(onClose).not.toHaveBeenCalled();
    settle();

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(useEditingStore.getState().notice).toBe(`Exported to ${NOTEBOOK}`);
    expect(real().map((body) => [body.format, body.path, body.overwrite])).toEqual([
      ['notebook', NOTEBOOK, false],
      ['notebook', NOTEBOOK, true],
    ]);
  });

  it("shows the server's reason when the recipe cannot be exported", async () => {
    const user = userEvent.setup();
    mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => {
        const body = JSON.parse(String(init?.body)) as ExportRequest;
        if (body.format === 'echodataflow') {
          return apiErrorResponse(400, 'UnsupportedRecipeError', "step 'sw' uses a sweep");
        }
        return answer(body);
      },
    });
    const onClose = vi.fn();
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(serverChoice());
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Export path' })).toHaveValue(NOTEBOOK));

    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));

    expect(await screen.findByText("step 'sw' uses a sweep")).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Export' })).toBeDisabled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('clears a failed dry run when the path or the format changes', async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => {
        const body = JSON.parse(String(init?.body)) as ExportRequest;
        if (body.format === 'echodataflow') {
          return apiErrorResponse(400, 'UnsupportedRecipeError', "step 'sw' uses a sweep");
        }
        return answer(body);
      },
    });
    renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    await user.click(serverChoice());
    const path = screen.getByRole('textbox', { name: 'Export path' });
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));
    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));
    expect(await screen.findByText("step 'sw' uses a sweep")).toBeInTheDocument();

    await user.type(path, 'C:/recipes/mine.py');
    expect(screen.queryByText("step 'sw' uses a sweep")).toBeNull();
    expect(await screen.findByText("step 'sw' uses a sweep")).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'Python script' }));
    expect(screen.queryByText("step 'sw' uses a sweep")).toBeNull();
    expect(path).toHaveValue('C:/recipes/mine.py');

    // An emptied path goes back to the default on the next format change.
    await user.clear(path);
    await user.click(screen.getByRole('radio', { name: 'Jupyter notebook' }));
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));
    expect(exportBodies(fetchMock).at(-1)).toMatchObject({ format: 'notebook', path: null, dry_run: true });
  });

  it('browses to a server folder, keeping the name, and the path counts as typed', async () => {
    const user = userEvent.setup();
    const folders = (path: string) => `GET /api/folders?path=${encodeURIComponent(path)}`;
    const roots = ['C:/recipes'];
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
      [folders('C:/recipes')]: { path: 'C:/recipes', parent: null, folders: ['HB1603'], files: ['a.yaml'], roots },
      [folders('C:/recipes/HB1603')]: {
        path: 'C:/recipes/HB1603',
        parent: 'C:/recipes',
        folders: [],
        files: [],
        roots,
      },
    });
    renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    await user.click(serverChoice());
    const path = screen.getByRole('textbox', { name: 'Export path' });
    await waitFor(() => expect(path).toHaveValue(NOTEBOOK));
    expect(screen.getByText('Path on the server')).toBeInTheDocument();
    expect(screen.queryByRole('group', { name: 'Folders on the server' })).toBeNull();

    await user.click(screen.getByRole('button', { name: 'Browse' }));
    await user.click(await screen.findByRole('button', { name: 'HB1603' }));
    expect(await screen.findByText('This folder is empty.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Use this folder' }));

    const chosen = 'C:/recipes/HB1603/stage9_pipeline.ipynb';
    expect(path).toHaveValue(chosen);
    expect(screen.queryByRole('group', { name: 'Folders on the server' })).toBeNull();
    expect(await screen.findByText(chosen, { selector: 'li' })).toBeInTheDocument();
    expect(exportBodies(fetchMock).at(-1)).toEqual({ format: 'notebook', path: chosen, overwrite: false, dry_run: true, include_tracker: false });
    await user.click(screen.getByRole('radio', { name: 'Python script' }));
    expect(path).toHaveValue(chosen);
  });

  /** A folder on this computer, in memory, as the File System Access API gives one. */
  class LocalFolderFake {
    folders = new Map<string, LocalFolderFake>();
    files = new Map<string, string>();
    constructor(readonly name: string) {}

    async getDirectoryHandle(name: string, options?: { create?: boolean }) {
      let folder = this.folders.get(name);
      if (!folder) {
        if (!options?.create) throw new DOMException('Not found', 'NotFoundError');
        folder = new LocalFolderFake(name);
        this.folders.set(name, folder);
      }
      return folder;
    }

    async getFileHandle(name: string, options?: { create?: boolean }) {
      if (!this.files.has(name)) {
        if (!options?.create) throw new DOMException('Not found', 'NotFoundError');
        this.files.set(name, '');
      }
      return localFile(name, (text) => this.files.set(name, text));
    }
  }

  function localFile(name: string, save: (text: string) => void) {
    return {
      name,
      createWritable: async () => {
        let text = '';
        return {
          write: async (data: string) => {
            text += data;
          },
          close: async () => save(text),
        };
      },
    };
  }

  const FLOW_FILES = ['flows_stage9_pipeline.py', 'flow_registry_entry.txt', 'README.md'];

  /** The export content route: the default name and each file's text. */
  function contentRoute(init: RequestInit | undefined) {
    const { format } = JSON.parse(String(init?.body)) as { format: ExportRequest['format'] };
    if (format === 'echodataflow') {
      return { format, name: 'stage9_pipeline', files: FLOW_FILES.map((name) => ({ name, text: `text of ${name}` })) };
    }
    const name = format === 'notebook' ? 'stage9_pipeline.ipynb' : 'stage9_pipeline.py';
    return { format, name, files: [{ name, text: `the ${format}` }] };
  }

  function contentCalls(fetchMock: ReturnType<typeof mockApi>): number {
    return fetchMock.mock.calls.filter(([url]) => url === `${BASE}/export/content`).length;
  }

  it('offers this computer for a file always, and for a flow where the browser has the folder window', async () => {
    const user = userEvent.setup();
    mockApi({ [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))) });
    const first = renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    await user.click(localChoice());
    expect(screen.getByText('Your browser downloads the file to its downloads folder.')).toBeInTheDocument();
    const buttons = within(screen.getByRole('dialog')).getAllByRole('button').map((button) => button.textContent);
    expect(buttons.slice(-2)).toEqual(['Download', 'Cancel']);
    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));
    expect(localChoice()).toBeDisabled();
    expect(localChoice()).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Export' })).toBeDisabled();
    first.unmount();

    vi.stubGlobal('showSaveFilePicker', vi.fn());
    vi.stubGlobal('showDirectoryPicker', vi.fn());
    renderWithClient(<ExportDialog session={session} onClose={() => {}} />, clientWithSession(session));
    await user.click(localChoice());
    expect(screen.getByText('Your browser asks where to save the file.')).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));
    expect(localChoice()).toBeChecked();
    expect(saveButton()).toBeEnabled();
  });

  it('downloads a script where the browser has no save window', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const onClose = vi.fn();
    mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
      [`POST ${BASE}/export/content`]: contentRoute,
    });
    const blobs: Blob[] = [];
    const revoke = vi.fn();
    vi.stubGlobal('URL', {
      createObjectURL: (blob: Blob) => `blob:${blobs.push(blob)}`,
      revokeObjectURL: revoke,
    });
    const names: string[] = [];
    const inDocument: boolean[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      names.push(this.download);
      inDocument.push(this.isConnected);
    });
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(localChoice());
    await user.click(screen.getByRole('radio', { name: 'Python script' }));

    await user.click(screen.getByRole('button', { name: 'Download' }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    click.mockRestore();
    expect(names).toEqual([`${session.graph.recipe.name}.py`]);
    expect(inDocument).toEqual([true]);
    expect(document.querySelector('a[download]')).toBeNull();
    expect(await blobs[0].text()).toBe('the script');
    expect(useEditingStore.getState().notice).toBe(`Saved ${session.graph.recipe.name}.py to this computer`);
    // The URL outlives the click, so the browser can start the download from it.
    expect(revoke).not.toHaveBeenCalled();
    vi.advanceTimersByTime(REVOKE_DELAY_MS);
    expect(revoke).toHaveBeenCalledWith('blob:1');
  });

  it('saves a notebook here: the window opens in the click, then the file is fetched and written', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
      [`POST ${BASE}/export/content`]: contentRoute,
    });
    const written: string[] = [];
    const picker = vi.fn(async () => {
      expect(contentCalls(fetchMock)).toBe(0);
      return localFile('mine.ipynb', (text) => written.push(text));
    });
    vi.stubGlobal('showSaveFilePicker', picker);
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(localChoice());

    await user.click(saveButton());

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(picker).toHaveBeenCalledWith({
      suggestedName: `${session.graph.recipe.name}.ipynb`,
      types: [{ description: 'Jupyter notebook', accept: { 'application/x-ipynb+json': ['.ipynb'] } }],
    });
    expect(bodyOf(fetchMock, `POST ${BASE}/export/content`)).toEqual({ format: 'notebook', include_tracker: false });
    expect(written).toEqual(['the notebook']);
    expect(useEditingStore.getState().notice).toBe('Saved mine.ipynb to this computer');
    expect(exportBodies(fetchMock).filter((body) => !body.dry_run)).toHaveLength(0);
  });

  it('does nothing when the save window is cancelled, and shows a server refusal', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
      [`POST ${BASE}/export/content`]: () => apiErrorResponse(422, 'RecipeValidationError', 'The recipe is invalid.'),
    });
    const picker = vi.fn().mockRejectedValueOnce(new DOMException('The user aborted a request.', 'AbortError'));
    picker.mockResolvedValue(localFile('x.py', () => {}));
    vi.stubGlobal('showSaveFilePicker', picker);
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(localChoice());
    await user.click(screen.getByRole('radio', { name: 'Python script' }));

    await user.click(saveButton());
    await waitFor(() => expect(picker).toHaveBeenCalledTimes(1));
    expect(contentCalls(fetchMock)).toBe(0);
    expect(screen.queryByText(/aborted/)).toBeNull();

    await user.click(saveButton());
    expect(await screen.findByText('The recipe is invalid.')).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('saves a flow into a folder named after it, asking before replacing files there', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const fetchMock = mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
      [`POST ${BASE}/export/content`]: contentRoute,
    });
    const chosen = new LocalFolderFake('work');
    const old = await chosen.getDirectoryHandle('stage9_pipeline', { create: true });
    old.files.set('README.md', 'mine');
    const picker = vi.fn(async () => {
      expect(contentCalls(fetchMock)).toBe(0);
      return chosen;
    });
    vi.stubGlobal('showDirectoryPicker', picker);
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(localChoice());
    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));

    await user.click(saveButton());
    expect(await screen.findByText('Already on this computer: work/stage9_pipeline/README.md.')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Overwrite on this computer' })).toBeChecked();
    expect(old.files.get('README.md')).toBe('mine');
    expect(old.files.size).toBe(1);
    expect(onClose).not.toHaveBeenCalled();

    await user.click(saveButton());

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(picker).toHaveBeenCalledTimes(1);
    expect(picker).toHaveBeenCalledWith({ mode: 'readwrite' });
    expect([...old.files.keys()].sort()).toEqual([...FLOW_FILES].sort());
    expect(old.files.get('README.md')).toBe('text of README.md');
    expect(useEditingStore.getState().notice).toBe('Saved stage9_pipeline to this computer');
  });

  it('saves a flow into a new folder at once', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    mockApi({
      [`POST ${BASE}/export`]: (init: RequestInit | undefined) => answer(JSON.parse(String(init?.body))),
      [`POST ${BASE}/export/content`]: contentRoute,
    });
    const chosen = new LocalFolderFake('work');
    vi.stubGlobal('showDirectoryPicker', vi.fn(async () => chosen));
    renderWithClient(<ExportDialog session={session} onClose={onClose} />, clientWithSession(session));
    await user.click(localChoice());
    await user.click(screen.getByRole('radio', { name: 'echodataflow flow' }));

    await user.click(saveButton());

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect([...chosen.folders.keys()]).toEqual(['stage9_pipeline']);
    expect(chosen.folders.get('stage9_pipeline')?.files.get('flow_registry_entry.txt')).toBe(
      'text of flow_registry_entry.txt',
    );
  });
});

describe('a session answer older than the one held', () => {
  it('is not taken', async () => {
    const client = clientWithSession(editableSession({ version: 6 }));
    mockApi({
      [`POST ${BASE}/sync`]: {
        session: editableSession({ version: 5 }),
        reloaded: ['sub/leaf.yaml'],
        conflicts: [],
        entries: [],
      },
    });
    const { result } = renderHook(() => useSync(SID), { wrapper: wrapperFor(client) });
    await act(() => result.current.mutateAsync());
    expect(client.getQueryData<SessionDocument>(queryKeys.session(SID))?.version).toBe(6);
  });
});

describe('an edit that fails', () => {
  it('refetches the session, whose version a batch failing part way has moved', async () => {
    const client = clientWithSession();
    mockApi({
      [`POST ${BASE}/edits`]: () => apiErrorResponse(422, 'EditRejected', 'bad', { problems: ['bad'] }),
    });
    const { result } = renderHook(() => useEdit(SID), { wrapper: wrapperFor(client) });
    await act(() =>
      result.current.mutateAsync([setParam('leaf_add', 'k', 7), setParam('leaf_add', 'k', 'x')]).catch(() => {}),
    );
    expect(client.getQueryState(queryKeys.session(SID))?.isInvalidated).toBe(true);
    expect(client.getQueryState(queryKeys.file(SID, 'sub/leaf.yaml'))?.isInvalidated).toBe(false);
  });
});

describe('files the server reloads from disk itself', () => {
  it('are named after a save', async () => {
    const user = userEvent.setup();
    const dirty = editableSession({ version: 4, dirty: ['sub/leaf.yaml'] });
    mockApi({
      [`POST ${BASE}/save`]: {
        session: editableSession({ version: 6 }),
        written: ['C:/recipes/sub/leaf.yaml'],
        reloaded: ['sub/chain.yaml'],
      },
    });
    renderWithClient(<SaveDialog session={dirty} onClose={() => {}} />, clientWithSession(dirty));
    await user.click(within(screen.getByRole('dialog', { name: 'Save' })).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(useEditingStore.getState().notice).toBe('Saved 1 file; sub/chain.yaml reloaded from disk'),
    );
  });

  it('are named after a run starts, and the session and its texts are refetched', async () => {
    const client = clientWithSession();
    mockApi({ [`POST ${BASE}/runs`]: { id: 'r1', session: SID, status: 'starting', reloaded: ['sub/leaf.yaml'] } });
    const { result } = renderHook(() => useStartRun(SID), { wrapper: wrapperFor(client) });
    await act(() => result.current.mutateAsync(RUN_ALL));
    expect(useEditingStore.getState().notice).toBe('sub/leaf.yaml reloaded from disk');
    expect(client.getQueryState(queryKeys.session(SID))?.isInvalidated).toBe(true);
    expect(client.getQueryState(queryKeys.file(SID, 'sub/leaf.yaml'))?.isInvalidated).toBe(true);
    expect(client.getQueryState(RUN_ALL_KEY)?.isInvalidated).toBe(true);
  });

  it('leave the session alone when there are none', async () => {
    const client = clientWithSession();
    mockApi({ [`POST ${BASE}/runs`]: { id: 'r1', session: SID, status: 'starting', reloaded: [] } });
    const { result } = renderHook(() => useStartRun(SID), { wrapper: wrapperFor(client) });
    await act(() => result.current.mutateAsync(RUN_ALL));
    expect(useEditingStore.getState().notice).toBeNull();
    expect(client.getQueryState(queryKeys.session(SID))?.isInvalidated).toBe(false);
  });
});
