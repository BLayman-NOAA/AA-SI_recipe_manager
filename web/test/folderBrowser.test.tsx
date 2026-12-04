import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { FolderListing } from '../src/api/models';
import { folderTrail, FolderBrowser, joinPath, splitPath } from '../src/shell/FolderBrowser';
import { apiErrorResponse, mockApi, renderWithClient } from './helpers';

const ROOT = 'C:/recipes';
const OTHER = 'D:/shared/recipes';

function listing(path: string | null, folders: string[] = [], files: string[] = [], roots = [ROOT]): FolderListing {
  const parent = path === null || roots.includes(path) ? null : splitPath(path).folder;
  return { path, parent, folders, files, roots };
}

function route(path: string | null): string {
  return path === null ? 'GET /api/folders' : `GET /api/folders?path=${encodeURIComponent(path)}`;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('path helpers', () => {
  it('split a path into its folder and name with forward slashes', () => {
    expect(splitPath('C:\\recipes\\HB1603\\out.ipynb')).toEqual({ folder: 'C:/recipes/HB1603', name: 'out.ipynb' });
    expect(splitPath('C:/recipes/echodataflow_out/flow/')).toEqual({
      folder: 'C:/recipes/echodataflow_out',
      name: 'flow',
    });
    expect(splitPath('C:/out.py')).toEqual({ folder: 'C:/', name: 'out.py' });
    expect(splitPath('/out.py')).toEqual({ folder: '/', name: 'out.py' });
    expect(splitPath('out.py')).toEqual({ folder: '', name: 'out.py' });
  });

  it('join a name onto a folder with one slash', () => {
    expect(joinPath('C:/recipes', 'out.py')).toBe('C:/recipes/out.py');
    expect(joinPath('C:/', 'out.py')).toBe('C:/out.py');
    expect(joinPath('C:/recipes', '')).toBe('C:/recipes');
  });

  it('trail a path from the root that holds it', () => {
    expect(folderTrail('C:/recipes/HB1603/UC1', [OTHER, ROOT])).toEqual([
      { label: 'recipes', path: ROOT },
      { label: 'HB1603', path: 'C:/recipes/HB1603' },
      { label: 'UC1', path: 'C:/recipes/HB1603/UC1' },
    ]);
    expect(folderTrail('C:/recipes2/x', [ROOT])).toEqual([{ label: 'C:/recipes2/x', path: 'C:/recipes2/x' }]);
  });
});

describe('FolderBrowser', () => {
  it('lists the subfolders to enter and the files greyed, and chooses the folder shown', async () => {
    const user = userEvent.setup();
    const onChoose = vi.fn();
    const fetchMock = mockApi({
      [route(ROOT)]: listing(ROOT, ['HB1603', 'HB2407'], ['survey.yaml']),
      [route(`${ROOT}/HB1603`)]: listing(`${ROOT}/HB1603`, ['UC1'], []),
    });
    renderWithClient(<FolderBrowser start={ROOT} onChoose={onChoose} />);

    const browser = screen.getByRole('group', { name: 'Folders on the server' });
    await user.click(await within(browser).findByRole('button', { name: 'HB1603' }));
    expect(await screen.findByRole('button', { name: 'UC1' })).toBeInTheDocument();
    const trail = screen.getByRole('navigation', { name: 'Folder path' });
    expect(within(trail).getByText('HB1603')).toHaveAttribute('aria-current', 'location');
    expect(screen.queryByText('survey.yaml')).toBeNull();

    await user.click(within(trail).getByRole('button', { name: 'recipes' }));
    const file = await screen.findByText('survey.yaml');
    expect(file.closest('li')).toHaveClass('rc-folder-file');
    expect(within(file.closest('li')!).queryByRole('button')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Use this folder' }));

    expect(onChoose).toHaveBeenCalledWith(ROOT);
    expect(fetchMock.mock.calls[1][0]).toBe(`/api/folders?path=${encodeURIComponent(`${ROOT}/HB1603`)}`);
  });

  it('opens a folder not made yet at the nearest one above it', async () => {
    const user = userEvent.setup();
    const onChoose = vi.fn();
    const missing = () => apiErrorResponse(404, 'FileNotFoundError', 'Folder not found');
    mockApi({
      [route(`${ROOT}/HB1603/new/deeper`)]: missing,
      [route(`${ROOT}/HB1603/new`)]: missing,
      [route(`${ROOT}/HB1603`)]: listing(`${ROOT}/HB1603`, ['UC1']),
    });
    renderWithClient(<FolderBrowser start={`${ROOT}/HB1603/new/deeper`} onChoose={onChoose} />);

    expect(await screen.findByRole('button', { name: 'UC1' })).toBeInTheDocument();
    expect(screen.queryByText('Folder not found')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Use this folder' }));
    expect(onChoose).toHaveBeenCalledWith(`${ROOT}/HB1603`);
  });

  it('enters the one root, and lists several to choose from', async () => {
    mockApi({
      [route(null)]: listing(null),
      [route(ROOT)]: listing(ROOT, ['HB1603']),
    });
    const single = renderWithClient(<FolderBrowser start={null} onChoose={() => {}} />);
    expect(await screen.findByRole('button', { name: 'HB1603' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Recipe roots' })).toBeNull();
    single.unmount();

    const user = userEvent.setup();
    mockApi({
      [route(null)]: listing(null, [], [], [ROOT, OTHER]),
      [route(OTHER)]: listing(OTHER, ['cruise'], [], [ROOT, OTHER]),
    });
    renderWithClient(<FolderBrowser start={null} onChoose={() => {}} />);
    expect(await screen.findByRole('button', { name: ROOT })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Use this folder' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: OTHER }));
    expect(await screen.findByRole('button', { name: 'cruise' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Recipe roots' }));
    expect(await screen.findByRole('button', { name: ROOT })).toBeInTheDocument();
  });

  it('opens a folder outside the roots at the roots', async () => {
    mockApi({
      [route('E:/elsewhere')]: () => apiErrorResponse(403, 'PathNotAllowed', 'E:/elsewhere is not under a recipe root.'),
      [route(null)]: listing(null, [], [], [ROOT, OTHER]),
    });
    renderWithClient(<FolderBrowser start="E:/elsewhere" onChoose={() => {}} />);

    expect(await screen.findByRole('button', { name: OTHER })).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/not under a recipe root/)).toBeNull());
  });

  it('enters the one root from a folder outside the roots', async () => {
    mockApi({
      [route('E:/elsewhere')]: () => apiErrorResponse(403, 'PathNotAllowed', 'E:/elsewhere is not under a recipe root.'),
      [route(null)]: listing(null),
      [route(ROOT)]: listing(ROOT, ['HB1603']),
    });
    renderWithClient(<FolderBrowser start="E:/elsewhere" onChoose={() => {}} />);

    expect(await screen.findByRole('button', { name: 'HB1603' })).toBeInTheDocument();
    expect(screen.queryByText(/not under a recipe root/)).toBeNull();
  });

  /** How many times a folder's listing was asked for. */
  function asked(fetchMock: ReturnType<typeof mockApi>, path: string): number {
    const url = `/api/folders?path=${encodeURIComponent(path)}`;
    return fetchMock.mock.calls.filter(([input]) => input === url).length;
  }

  const settled = () => new Promise((resolve) => setTimeout(resolve, 150));

  it('lists the roots with the error when the one root is missing, and asks for it once', async () => {
    const user = userEvent.setup();
    let made = false;
    const fetchMock = mockApi({
      [route(null)]: listing(null),
      [route(ROOT)]: () =>
        made ? listing(ROOT, ['HB1603']) : apiErrorResponse(404, 'FileNotFoundError', `Folder not found: ${ROOT}`),
      [route('C:/')]: () => apiErrorResponse(403, 'PathNotAllowed', 'C:/ is not under a recipe root.'),
    });
    renderWithClient(<FolderBrowser start={null} onChoose={() => {}} />);

    await settled();
    expect(asked(fetchMock, ROOT)).toBe(1);
    expect(asked(fetchMock, 'C:/')).toBe(1);
    expect(screen.getByText(`Folder not found: ${ROOT}`)).toBeInTheDocument();
    expect(screen.queryByText(/not under a recipe root/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Use this folder' })).toBeDisabled();

    // The root still opens by hand: while it is missing the error comes back, and once made it lists.
    await user.click(screen.getByRole('button', { name: ROOT }));
    await settled();
    expect(asked(fetchMock, ROOT)).toBe(2);
    expect(screen.getByText(`Folder not found: ${ROOT}`)).toBeInTheDocument();

    made = true;
    await user.click(screen.getByRole('button', { name: ROOT }));
    expect(await screen.findByRole('button', { name: 'HB1603' })).toBeInTheDocument();
    expect(screen.queryByText(`Folder not found: ${ROOT}`)).toBeNull();
    expect(asked(fetchMock, ROOT)).toBe(3);
  });

  it('lists the roots with the error when the one root cannot be read', async () => {
    const fetchMock = mockApi({
      [route(null)]: listing(null),
      [route(ROOT)]: () => apiErrorResponse(403, 'PathNotAllowed', `${ROOT} cannot be read.`),
    });
    renderWithClient(<FolderBrowser start={null} onChoose={() => {}} />);

    await settled();
    expect(asked(fetchMock, ROOT)).toBe(1);
    expect(screen.getByText(`${ROOT} cannot be read.`)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: ROOT })).toBeInTheDocument();
  });

  it('says to restart a server older than the page, without walking up the path', async () => {
    const fetchMock = mockApi({
      [route(`${ROOT}/HB1603`)]: () => apiErrorResponse(404, 'not_found', 'Not Found'),
    });
    renderWithClient(<FolderBrowser start={`${ROOT}/HB1603`} onChoose={() => {}} />);

    expect(await screen.findByText(/Restart aa-recipe serve/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      `/api/folders?path=${encodeURIComponent(`${ROOT}/HB1603`)}`,
    ]);
    expect(screen.getByRole('button', { name: 'Use this folder' })).toBeDisabled();
  });
});
