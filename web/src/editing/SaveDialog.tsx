import { useState } from 'react';
import { errorPaths, isApiError } from '../api/client';
import { hasUnsaved, keptInputs, unsavedInputs, type SessionDocument } from '../api/models';
import { useMutationError, useReload, useSave } from '../api/queries';
import { Dialog } from '../shell/Dialog';
import { andList, plural, valueText } from '../text';
import { reloadNotice, useEditingStore } from './store';

/** The labels of the session files whose origins a 409's `details.paths` names; others as given. */
export function labelsOfPaths(session: SessionDocument, paths: string[]): string[] {
  return paths.map((path) => session.files.find((file) => file.origin === path)?.path ?? path);
}

/** The notice after a save, with the files the server reloaded from disk before it. */
export function savedNotice(written: string[], reloaded: string[] = []): string {
  const saved =
    written.length === 0 ? 'Nothing to save: the files match the disk' : `Saved ${plural(written.length, 'file')}`;
  return reloaded.length === 0 ? saved : `${saved}; ${reloadNotice(reloaded)}`;
}

/** The files Save writes: the edited ones, then those that take an input value from the session. */
export function filesToSave(session: Pick<SessionDocument, 'dirty' | 'inputs'>): string[] {
  const files = [...session.dirty];
  for (const entry of unsavedInputs(session)) {
    if (!files.includes(entry.document)) files.push(entry.document);
  }
  return files;
}

/**
 * The values set in the session that a save writes as defaults, and those it leaves.
 * `into` is `files` for Save, which writes each into the file that declares it, and
 * `copy` for Save As, which writes them into the saved recipe.
 */
export function SavedValues({ session, into = 'files' }: { session: SessionDocument; into?: 'files' | 'copy' }) {
  const unsaved = unsavedInputs(session);
  const kept = keptInputs(session);
  if (unsaved.length === 0 && kept.length === 0) return null;
  const pronoun = kept.length === 1 ? 'it' : 'them';
  return (
    <>
      {unsaved.length > 0 && (
        <>
          <p>
            {into === 'files'
              ? 'Input values changed in this session, written as the defaults in their files:'
              : 'Input values changed in this session, written as defaults into the saved recipe:'}
          </p>
          <ul className="rc-dialog-list" aria-label="Values to save">
            {unsaved.map((entry) => (
              <li key={entry.name}>
                <span className="rc-mono">{entry.name}</span>
                {`: ${valueText(entry.default)} to ${valueText(entry.value)}`}
                <span className="rc-row-sub rc-mono"> {entry.document}</span>
              </li>
            ))}
          </ul>
        </>
      )}
      {kept.length > 0 && (
        <p className="rc-row-sub">
          {`Save leaves ${andList(kept)} in this session: the run config file sets ${pronoun}, the recipe declares ${pronoun} required, or the session does not edit the file that declares ${pronoun}.`}
        </p>
      )}
    </>
  );
}

/** File > Save: lists the files and values it writes, then writes them over the originals. */
export function SaveDialog({ session, onClose }: { session: SessionDocument; onClose: () => void }) {
  const save = useSave(session.id);
  const reload = useReload(session.id);
  const error = useMutationError(save);
  /** Files changed on disk since the session read them, after a 409 ChangedOnDisk. */
  const [changed, setChanged] = useState<string[] | null>(null);
  const setNotice = useEditingStore((state) => state.setNotice);

  const write = (overwrite: boolean) =>
    save.mutate(overwrite, {
      onSuccess: (response) => {
        setNotice(savedNotice(response.written, response.reloaded));
        onClose();
      },
      onError: (failure) => {
        if (isApiError(failure, 'ChangedOnDisk')) setChanged(labelsOfPaths(session, errorPaths(failure)));
      },
    });

  const origins = new Map(session.files.map((file) => [file.path, file.origin]));
  const files = filesToSave(session);

  if (changed) {
    return (
      <Dialog title="Save" onClose={onClose}>
        <p>These files changed on disk since the session read them:</p>
        <ul className="rc-dialog-list">
          {changed.map((path) => (
            <li key={path} className="rc-mono">
              {path}
            </li>
          ))}
        </ul>
        <p className="rc-row-sub">
          Overwrite writes the session's version over them. Reload from disk takes the disk's text and replaces the
          session's edits to them; Undo brings the edits back.
        </p>
        <div className="rc-dialog-actions">
          <button type="button" className="rc-button rc-primary" disabled={save.isPending} onClick={() => write(true)}>
            Overwrite
          </button>
          <button
            type="button"
            className="rc-button"
            disabled={reload.isPending}
            onClick={() => {
              reload.mutate(changed);
              onClose();
            }}
          >
            Reload from disk
          </button>
          <button type="button" className="rc-button" onClick={onClose}>
            Cancel
          </button>
        </div>
      </Dialog>
    );
  }

  return (
    <Dialog title="Save" onClose={onClose}>
      {files.length === 0 ? (
        <p>Nothing is unsaved.</p>
      ) : (
        <>
          <p>{`Write ${plural(files.length, 'file')} over the original:`}</p>
          <ul className="rc-dialog-list" aria-label="Files to save">
            {files.map((path) => (
              <li key={path}>
                <span className="rc-mono">{path}</span>
                <span className="rc-row-sub rc-mono"> {origins.get(path) ?? ''}</span>
              </li>
            ))}
          </ul>
        </>
      )}
      <SavedValues session={session} />
      {files.length > 0 && (
        <p className="rc-status-warning">
          Save writes these files on disk. Other recipes and people that use them get the change.
        </p>
      )}
      {error && !isApiError(save.error, 'ChangedOnDisk') && <p className="rc-error-text">{error}</p>}
      <div className="rc-dialog-actions">
        <button
          type="button"
          className="rc-button rc-primary"
          autoFocus
          disabled={save.isPending || !hasUnsaved(session)}
          onClick={() => write(false)}
        >
          Save
        </button>
        <button type="button" className="rc-button" onClick={onClose}>
          Cancel
        </button>
      </div>
    </Dialog>
  );
}
