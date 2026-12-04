import { useEffect, useRef, useState } from 'react';
import { ApiError, errorPaths, isApiError, serverMessage } from '../api/client';
import { keptInputs, unsavedInputs, type ExportFormat, type ExportResult, type SessionDocument } from '../api/models';
import { useExport, useExportContent, useMutationError } from '../api/queries';
import { Dialog } from '../shell/Dialog';
import { FolderBrowser, joinPath, splitPath } from '../shell/FolderBrowser';
import { andList } from '../text';
import {
  canPickFile,
  canSaveLocally,
  downloadFile,
  errorNamed,
  filesInTheWay,
  pickFile,
  pickFolder,
  writeFile,
  writeFolder,
  type LocalFolder,
} from './saveLocal';
import { useEditingStore } from './store';

/** The formats offered, with the label of each choice and its one line note. */
export const EXPORT_FORMATS: { format: ExportFormat; label: string; note: string }[] = [
  {
    format: 'notebook',
    label: 'Jupyter notebook',
    note: 'A notebook with a cell per step, to run the recipe or work on a step by hand.',
  },
  {
    format: 'script',
    label: 'Python script',
    note: 'A script that runs the steps in order, with no recipe manager run around it.',
  },
  {
    format: 'echodataflow',
    label: 'echodataflow flow',
    note:
      'A Prefect flow that runs the recipe once, end to end. The folder holds the flow module, ' +
      'its registry entry, parameter and deploy config fragments, requirements.txt and a README.',
  },
];

/** Where an export goes: a path on the server, or this computer through the browser. */
type Destination = 'server' | 'local';

/** The suffix of each single file format's default name. */
const SUFFIXES = { notebook: '.ipynb', script: '.py' } as const;

/** How long after the last keystroke a typed path is previewed, in ms. */
export const PREVIEW_DELAY_MS = 400;

/** What saving on this computer does for a format, in this browser. */
function localNote(format: ExportFormat): string {
  if (format === 'echodataflow') {
    return canSaveLocally(format)
      ? 'Your browser asks for a folder; the flow goes in a folder named after it there.'
      : 'This browser cannot save a folder of files. Use Chrome or Edge, or the server.';
  }
  return canPickFile()
    ? 'Your browser asks where to save the file.'
    : 'Your browser downloads the file to its downloads folder.';
}

/** The main button's label for a destination. */
function actionLabel(format: ExportFormat, destination: Destination | null): string {
  if (destination !== 'local') return 'Export';
  return format !== 'echodataflow' && !canPickFile() ? 'Download' : 'Save…';
}

/** One choice of where to save, as a card with its note. */
function DestinationChoice(props: {
  label: string;
  note: string;
  checked: boolean;
  disabled?: boolean;
  onChoose: () => void;
}) {
  return (
    <label className="rc-choice-card">
      <input
        type="radio"
        name="export-destination"
        checked={props.checked}
        disabled={props.disabled}
        onChange={props.onChoose}
      />
      <span>
        <span className="rc-choice-title">{props.label}</span>
        <span className="rc-choice-note">{props.note}</span>
      </span>
    </label>
  );
}

/** The dry run report: the files an export would write. */
function ExportReport({ result }: { result: ExportResult }) {
  return (
    <div className="rc-export-report">
      <div className="rc-export-section">
        <div className="rc-field-name">Files to write</div>
        <ul className="rc-dialog-list">
          {result.written.map((path) => (
            <li key={path} className="rc-mono">
              {path}
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}

/**
 * File > Export: the recipe as it is now, as a notebook, script or
 * echodataflow flow. The user chooses where it goes first: a path on the
 * server, previewed by a dry run as it is typed or browsed to, or this
 * computer through the browser's own save window.
 */
export function ExportDialog({ session, onClose }: { session: SessionDocument; onClose: () => void }) {
  const exporter = useExport(session.id);
  const error = useMutationError(exporter);
  const content = useExportContent(session.id);
  const contentError = useMutationError(content);
  const setNotice = useEditingStore((state) => state.setNotice);
  const [format, setFormat] = useState<ExportFormat>('notebook');
  /** Whether a notebook gets the round trip tracker; off unless ticked. */
  const [tracker, setTracker] = useState(false);
  const includeTracker = format === 'notebook' && tracker;
  const [destination, setDestination] = useState<Destination | null>(null);
  const [path, setPath] = useState('');
  /** Whether the path was typed, so a format change keeps it. */
  const [typed, setTyped] = useState(false);
  const [overwrite, setOverwrite] = useState(false);
  const [report, setReport] = useState<ExportResult | null>(null);
  /** Files an Export found in the way, after a 409 TargetExists. */
  const [inTheWay, setInTheWay] = useState<string[] | null>(null);
  const [browsing, setBrowsing] = useState(false);
  /** Flow files already on this computer, after a save found them. */
  const [localInTheWay, setLocalInTheWay] = useState<string[] | null>(null);
  const [localOverwrite, setLocalOverwrite] = useState(false);
  /** A failure writing on this computer; a server refusal is in `content`. */
  const [saveError, setSaveError] = useState<string | null>(null);
  /** The folder on this computer a flow save chose, used again to overwrite. */
  const localFolder = useRef<LocalFolder | null>(null);
  /** The newest preview asked for; an answer to an older one is dropped. */
  const asked = useRef(0);
  const { mutate } = exporter;
  /** An Export is writing. What it was asked with stays as it is until the answer. */
  const exporting = exporter.isPending && exporter.variables?.dry_run === false;

  // The preview, for the server only: at once for the default path of the
  // format chosen, and a moment after the last keystroke for a typed one. An
  // emptied field waits.
  const onServer = destination === 'server';
  const previewPath = typed ? path.trim() : null;
  useEffect(() => {
    const id = ++asked.current;
    if (!onServer || previewPath === '') return undefined;
    const send = () => {
      // An Export started meanwhile owns the mutation; a preview would take
      // its answer away.
      if (id !== asked.current) return;
      mutate(
        { format, path: previewPath, overwrite: false, dry_run: true, include_tracker: includeTracker },
        {
          onSuccess: (response) => {
            if (id !== asked.current) return;
            if (previewPath === null) setPath(response.result.target);
            setReport(response.result);
          },
        },
      );
    };
    if (previewPath === null) {
      send();
      return undefined;
    }
    const timer = window.setTimeout(send, PREVIEW_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [onServer, format, previewPath, includeTracker, mutate]);

  const clearReport = () => {
    exporter.reset();
    setReport(null);
    setInTheWay(null);
    setOverwrite(false);
  };

  const clearLocal = () => {
    content.reset();
    setSaveError(null);
    setLocalInTheWay(null);
    setLocalOverwrite(false);
    localFolder.current = null;
  };

  const chooseFormat = (chosen: ExportFormat) => {
    clearReport();
    clearLocal();
    setFormat(chosen);
    if (destination === 'local' && !canSaveLocally(chosen)) setDestination(null);
    // An emptied field goes back to the format's default.
    if (!path.trim()) setTyped(false);
    if (!typed) setPath('');
  };

  const chooseDestination = (chosen: Destination) => {
    clearReport();
    clearLocal();
    setBrowsing(false);
    setDestination(chosen);
  };

  const typePath = (value: string) => {
    clearReport();
    setTyped(true);
    setPath(value);
  };

  // A folder chosen in the browser replaces the folder part and keeps the name.
  const chooseFolder = (folder: string) => {
    setBrowsing(false);
    typePath(joinPath(folder, splitPath(path).name));
  };

  const runExport = () => {
    asked.current += 1;
    setBrowsing(false);
    mutate(
      { format, path: path.trim() || null, overwrite, dry_run: false, include_tracker: includeTracker },
      {
        onSuccess: (response) => {
          setNotice(`Exported to ${response.result.target}`);
          onClose();
        },
        onError: (failure) => {
          if (!isApiError(failure, 'TargetExists')) return;
          setOverwrite(true);
          setInTheWay(errorPaths(failure));
        },
      },
    );
  };

  const saved = (name: string) => {
    setNotice(`Saved ${name} to this computer`);
    onClose();
  };

  // The browser's window is opened first, in the click, as the browser
  // requires; the files are fetched after it. A browser without the save
  // window downloads a notebook or script instead.
  const saveHere = async () => {
    content.reset();
    setSaveError(null);
    try {
      if (format === 'echodataflow') {
        const again = localOverwrite ? localFolder.current : null;
        const parent = again ?? (await pickFolder());
        localFolder.current = parent;
        const response = await content.mutateAsync({ format, include_tracker: includeTracker });
        const found = localOverwrite ? [] : await filesInTheWay(parent, response.name, response.files);
        if (found.length > 0) {
          setLocalInTheWay(found.map((name) => `${parent.name}/${response.name}/${name}`));
          setLocalOverwrite(true);
          return;
        }
        await writeFolder(parent, response.name, response.files);
        saved(response.name);
      } else {
        const name = `${session.graph.recipe.name}${SUFFIXES[format]}`;
        const file = canPickFile() ? await pickFile(format, name) : null;
        const response = await content.mutateAsync({ format, include_tracker: includeTracker });
        const text = response.files[0].text;
        if (file) await writeFile(file, text);
        else downloadFile(name, text);
        saved(file?.name ?? name);
      }
    } catch (failure) {
      // A cancelled window does nothing; a server refusal shows from `content`.
      if (errorNamed(failure, 'AbortError') || failure instanceof ApiError) return;
      setSaveError(failure instanceof Error ? failure.message : String(failure));
    }
  };

  const blocked =
    destination === null ||
    (onServer ? exporter.isPending || !path.trim() : content.isPending);
  const existing = inTheWay ?? report?.existing ?? [];
  const showError = error && !isApiError(exporter.error, 'TargetExists');
  const note = EXPORT_FORMATS.find((entry) => entry.format === format)?.note;
  const localError = contentError ? serverMessage(content.error) : saveError;

  return (
    <Dialog title="Export" onClose={onClose}>
      <div className="rc-field" role="radiogroup" aria-label="Export format">
        <div className="rc-field-name">Format</div>
        {EXPORT_FORMATS.map((entry) => (
          <label key={entry.format} className="rc-check">
            <input
              type="radio"
              name="export-format"
              checked={format === entry.format}
              disabled={exporting}
              onChange={() => chooseFormat(entry.format)}
            />
            {entry.label}
          </label>
        ))}
      </div>
      <p className="rc-row-sub">{note}</p>
      {format === 'notebook' && (
        <div className="rc-suboptions" role="group" aria-label="Notebook options">
          <div className="rc-field-name">Notebook options</div>
          <label className="rc-check">
            <input
              type="checkbox"
              checked={tracker}
              disabled={exporting}
              onChange={(event) => setTracker(event.target.checked)}
            />
            Include the tracker
          </label>
          <p className="rc-row-sub">
            Wraps each step so the notebook records the values it runs with, and saves the recipe with
            your changes as pipeline_modified.yaml.
          </p>
        </div>
      )}
      <div className="rc-field" role="radiogroup" aria-label="Save to">
        <div className="rc-field-name">Save to</div>
        <div className="rc-choice-cards">
          <DestinationChoice
            label="The server"
            note="A path under the recipe roots, on the machine running the recipe manager."
            checked={destination === 'server'}
            disabled={exporting}
            onChoose={() => chooseDestination('server')}
          />
          <DestinationChoice
            label="This computer"
            note={localNote(format)}
            checked={destination === 'local'}
            disabled={exporting || !canSaveLocally(format)}
            onChoose={() => chooseDestination('local')}
          />
        </div>
      </div>
      {onServer && (
        <>
          <div className="rc-field">
            <div className="rc-field-name">Path on the server</div>
            <div className="rc-path-row">
              <input
                className="rc-input rc-mono"
                aria-label="Export path"
                value={path}
                disabled={exporting}
                onChange={(event) => typePath(event.target.value)}
              />
              <button
                type="button"
                className="rc-button"
                aria-expanded={browsing}
                disabled={exporting}
                onClick={() => setBrowsing((open) => !open)}
              >
                Browse
              </button>
            </div>
            {browsing && <FolderBrowser start={splitPath(path).folder || null} onChoose={chooseFolder} />}
          </div>
          {existing.length > 0 && (
            <>
              <p className="rc-status-warning">{`Would replace: ${andList(existing)}.`}</p>
              <label className="rc-check">
                <input
                  type="checkbox"
                  checked={overwrite}
                  onChange={(event) => setOverwrite(event.target.checked)}
                />
                Overwrite
              </label>
            </>
          )}
          {inTheWay && <p>These files exist. Overwrite is ticked; Export again to replace them.</p>}
          {report && <ExportReport result={report} />}
          {showError && <p className="rc-error-text">{serverMessage(exporter.error)}</p>}
        </>
      )}
      {destination === 'local' && localInTheWay && (
        <>
          <p className="rc-status-warning">{`Already on this computer: ${andList(localInTheWay)}.`}</p>
          <label className="rc-check">
            <input
              type="checkbox"
              checked={localOverwrite}
              onChange={(event) => setLocalOverwrite(event.target.checked)}
            />
            Overwrite on this computer
          </label>
          {localOverwrite && <p>Overwrite is ticked; save again to replace them in the same folder.</p>}
        </>
      )}
      {destination === 'local' && localError && <p className="rc-error-text">{localError}</p>}
      {unsavedNote(session) && <p className="rc-row-sub">{unsavedNote(session)}</p>}
      <div className="rc-dialog-actions">
        <span className="rc-spacer" />
        <button
          type="button"
          className="rc-button rc-primary"
          disabled={blocked}
          onClick={onServer ? runExport : () => void saveHere()}
        >
          {actionLabel(format, destination)}
        </button>
        <button type="button" className="rc-button" onClick={onClose}>
          Cancel
        </button>
      </div>
    </Dialog>
  );
}

/** What of the session's unsaved state an export carries, or null when there is none. */
export function unsavedNote(session: Pick<SessionDocument, 'dirty' | 'inputs'>): string | null {
  const parts = [];
  if (session.dirty.length > 0) parts.push('the unsaved edits');
  if (unsavedInputs(session).length > 0 || keptInputs(session).length > 0) {
    parts.push('the input values set in this session');
  }
  return parts.length > 0 ? `The export includes ${parts.join(' and ')}.` : null;
}
