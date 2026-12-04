/**
 * Saving an export on this computer through the browser's File System Access
 * API, which Chrome and Edge have. TypeScript's DOM types lack the pickers,
 * so the few members used are declared here.
 */
import type { ExportFile, ExportFormat } from '../api/models';

interface LocalWritable {
  write(data: string): Promise<void>;
  close(): Promise<void>;
}

/** A file on this computer the page may write. */
export interface LocalFile {
  readonly name: string;
  createWritable(): Promise<LocalWritable>;
}

/** A folder on this computer the page may write in. */
export interface LocalFolder {
  readonly name: string;
  getDirectoryHandle(name: string, options?: { create?: boolean }): Promise<LocalFolder>;
  getFileHandle(name: string, options?: { create?: boolean }): Promise<LocalFile>;
}

interface FileType {
  description: string;
  accept: Record<string, string[]>;
}

interface Pickers {
  showSaveFilePicker?: (options: { suggestedName?: string; types?: FileType[] }) => Promise<LocalFile>;
  showDirectoryPicker?: (options?: { mode?: 'read' | 'readwrite' }) => Promise<LocalFolder>;
}

/** The file type each single file format is offered as in the save window. */
const FILE_TYPES: Record<Exclude<ExportFormat, 'echodataflow'>, FileType> = {
  notebook: { description: 'Jupyter notebook', accept: { 'application/x-ipynb+json': ['.ipynb'] } },
  script: { description: 'Python script', accept: { 'text/x-python': ['.py'] } },
};

function pickers(): Pickers {
  return window as unknown as Pickers;
}

/** Whether the browser has the save window; without it a file is downloaded. */
export function canPickFile(): boolean {
  return typeof pickers().showSaveFilePicker === 'function';
}

/**
 * Whether a format can be saved here. A notebook or script always can, as a
 * download at least; a flow is a folder of files and needs the folder window.
 */
export function canSaveLocally(format: ExportFormat): boolean {
  return format !== 'echodataflow' || typeof pickers().showDirectoryPicker === 'function';
}

/** How long a download's URL is kept after the click, in ms: the browser starts the download from it. */
export const REVOKE_DELAY_MS = 60_000;

/** Download a text as a file, where the browser has no save window. */
export function downloadFile(name: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: 'application/octet-stream' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  // Some browsers only follow a click on a link that is in the document.
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), REVOKE_DELAY_MS);
}

/** Ask where to save a notebook or script. Call it in the click, before any request. */
export function pickFile(format: Exclude<ExportFormat, 'echodataflow'>, suggestedName: string): Promise<LocalFile> {
  return pickers().showSaveFilePicker!({ suggestedName, types: [FILE_TYPES[format]] });
}

/** Ask which folder an echodataflow flow's folder goes in. Call it in the click, before any request. */
export function pickFolder(): Promise<LocalFolder> {
  return pickers().showDirectoryPicker!({ mode: 'readwrite' });
}

/** Whether an error is a DOMException (or alike) of one name, as AbortError for a cancelled picker. */
export function errorNamed(error: unknown, name: string): boolean {
  return (error as { name?: unknown } | null)?.name === name;
}

/** Replace a file's contents with a text. */
export async function writeFile(file: LocalFile, text: string): Promise<void> {
  const writable = await file.createWritable();
  await writable.write(text);
  await writable.close();
}

/** The files of a flow already in its folder `name` inside `parent`; none when the folder is new. */
export async function filesInTheWay(parent: LocalFolder, name: string, files: ExportFile[]): Promise<string[]> {
  let folder: LocalFolder;
  try {
    folder = await parent.getDirectoryHandle(name);
  } catch (error) {
    if (errorNamed(error, 'NotFoundError')) return [];
    throw error;
  }
  const found: string[] = [];
  for (const file of files) {
    try {
      await folder.getFileHandle(file.name);
      found.push(file.name);
    } catch (error) {
      // A folder of the file's name is in the way too.
      if (errorNamed(error, 'TypeMismatchError')) found.push(file.name);
      else if (!errorNamed(error, 'NotFoundError')) throw error;
    }
  }
  return found;
}

/** Write a flow's files into its folder `name` inside `parent`, making the folder. */
export async function writeFolder(parent: LocalFolder, name: string, files: ExportFile[]): Promise<void> {
  const folder = await parent.getDirectoryHandle(name, { create: true });
  for (const file of files) {
    await writeFile(await folder.getFileHandle(file.name, { create: true }), file.text);
  }
}
