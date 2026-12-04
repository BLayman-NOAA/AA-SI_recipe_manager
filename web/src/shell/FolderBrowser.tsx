import { useEffect, useState } from 'react';
import { ApiError, isApiError, serverMessage } from '../api/client';
import { useFolder } from '../api/queries';
import { FILE_ICON, FOLDER_ICON } from './icons';

/** A path's folder and name, with forward slashes; a drive or the root keeps its slash. */
export function splitPath(path: string): { folder: string; name: string } {
  let posix = path.trim().replace(/\\/g, '/');
  if (posix.length > 1 && posix.endsWith('/') && !/^[A-Za-z]:\/$/.test(posix)) posix = posix.slice(0, -1);
  const cut = posix.lastIndexOf('/');
  if (cut < 0) return { folder: '', name: posix };
  let folder = posix.slice(0, cut);
  if (folder === '' || /^[A-Za-z]:$/.test(folder)) folder += '/';
  return { folder, name: posix.slice(cut + 1) };
}

/** A name joined onto a folder with one forward slash. */
export function joinPath(folder: string, name: string): string {
  if (!name) return folder;
  return folder.endsWith('/') ? `${folder}${name}` : `${folder}/${name}`;
}

/** The folders from the root that holds a path down to the path, each with its label. */
export function folderTrail(path: string, roots: string[]): { label: string; path: string }[] {
  const holding = roots
    .filter((root) => path === root || path.startsWith(root.endsWith('/') ? root : `${root}/`))
    .sort((a, b) => b.length - a.length);
  const root = holding[0];
  if (root === undefined) return [{ label: path, path }];
  const trail = [{ label: splitPath(root).name || root, path: root }];
  let at = root;
  for (const part of path.slice(root.length).split('/').filter(Boolean)) {
    at = joinPath(at, part);
    trail.push({ label: part, path: at });
  }
  return trail;
}

/** A path the server will not list: outside the roots, relative, or a file. */
function refused(error: Error | null): boolean {
  return error instanceof ApiError && (error.status === 400 || error.status === 403);
}

function Icon({ path }: { path: string }) {
  return (
    <svg className="rc-folder-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d={path} />
    </svg>
  );
}

interface FolderBrowserProps {
  /** The folder to open at. One that does not exist yet opens at the nearest one above it. */
  start: string | null;
  /** Called with the folder shown when the user chooses it. */
  onChoose: (folder: string) => void;
}

/**
 * The folders under the server's recipe roots: breadcrumbs from the root,
 * the subfolders to enter, and the files there, greyed, for context.
 */
export function FolderBrowser({ start, onChoose }: FolderBrowserProps) {
  const [current, setCurrent] = useState<string | null>(start || null);
  /** The folders that would not open since the user last chose one, each with its error. */
  const [walked, setWalked] = useState<{ path: string; error: Error }[]>([]);
  const listing = useFolder(current);
  const { data, error } = listing;

  /** Open the folder the user chose; null lists the roots. */
  const open = (folder: string | null) => {
    setWalked([]);
    setCurrent(folder);
  };

  // A folder not made yet opens at the nearest one above it, and one outside
  // the roots or not a folder opens at the roots. Other errors are shown.
  const moves = current !== null && (isApiError(error, 'FileNotFoundError') || refused(error));
  useEffect(() => {
    if (!moves || current === null || error === null) return;
    const above = splitPath(current).folder;
    const walk = isApiError(error, 'FileNotFoundError') && above && above !== current;
    setWalked((before) => [...before, { path: current, error }]);
    setCurrent(walk ? above : null);
  }, [moves, current, error]);

  // With one root there is nothing to choose between, unless it would not open.
  useEffect(() => {
    if (current !== null || data?.path !== null || data.roots.length !== 1) return;
    const root = data.roots[0];
    if (!walked.some((step) => step.path === root)) setCurrent(root);
  }, [current, data, walked]);

  const roots = data?.roots ?? [];
  const trail = data?.path ? folderTrail(data.path, roots) : [];
  const failed = error && !moves;
  // A root that would not open is said above the roots, where the walk ended.
  const unreachable = current === null ? walked.find((step) => roots.includes(step.path)) : undefined;
  const empty = data?.path && data.folders.length === 0 && data.files.length === 0;

  return (
    <div className="rc-folder-browser" role="group" aria-label="Folders on the server">
      <nav className="rc-folder-trail" aria-label="Folder path">
        {roots.length > 1 &&
          (trail.length > 0 ? (
            <>
              <button type="button" className="rc-link-button" onClick={() => open(null)}>
                Recipe roots
              </button>
              <span className="rc-folder-sep">/</span>
            </>
          ) : (
            <span aria-current="location">Recipe roots</span>
          ))}
        {trail.map((crumb, index) =>
          index === trail.length - 1 ? (
            <span key={crumb.path} aria-current="location" title={crumb.path}>
              {crumb.label}
            </span>
          ) : (
            <span key={crumb.path}>
              <button type="button" className="rc-link-button" title={crumb.path} onClick={() => open(crumb.path)}>
                {crumb.label}
              </button>
              <span className="rc-folder-sep">/</span>
            </span>
          ),
        )}
      </nav>
      {listing.isPending && <p className="rc-muted">Loading</p>}
      {failed && <p className="rc-error-text">{serverMessage(error)}</p>}
      {unreachable && <p className="rc-error-text">{serverMessage(unreachable.error)}</p>}
      {data && (
        <ul className="rc-folder-list">
          {data.path === null
            ? data.roots.map((root) => (
                <li key={root}>
                  <button type="button" className="rc-folder-entry" onClick={() => open(root)}>
                    <Icon path={FOLDER_ICON} />
                    {root}
                  </button>
                </li>
              ))
            : data.folders.map((name) => (
                <li key={name}>
                  <button
                    type="button"
                    className="rc-folder-entry"
                    onClick={() => open(joinPath(data.path ?? '', name))}
                  >
                    <Icon path={FOLDER_ICON} />
                    {name}
                  </button>
                </li>
              ))}
          {data.path !== null &&
            data.files.map((name) => (
              <li key={`file:${name}`} className="rc-folder-file">
                <Icon path={FILE_ICON} />
                {name}
              </li>
            ))}
          {empty && <li className="rc-muted">This folder is empty.</li>}
        </ul>
      )}
      <div className="rc-folder-actions">
        <button
          type="button"
          className="rc-button rc-small"
          disabled={!data?.path}
          onClick={() => data?.path && onChoose(data.path)}
        >
          Use this folder
        </button>
      </div>
    </div>
  );
}
