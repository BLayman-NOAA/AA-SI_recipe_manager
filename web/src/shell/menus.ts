/** The menu bar's menus as data, built from the client state and its commands. */
import type { SessionSummary } from '../api/models';
import { historyLabel } from '../editing/operations';
import { TEXT_SIZES, type Direction, type Theme } from '../state/view';
import { opsUrl } from './links';
import { PANES, type PaneId } from './panes';

export interface MenuItem {
  id: string;
  label: string;
  shortcut?: string;
  enabled: boolean;
  /** Milestone that brings a disabled item, shown as its tooltip. */
  milestone?: number;
  /** The item's tooltip, when it has one of its own. */
  title?: string;
  /** Set for toggles: whether the option is on. */
  checked?: boolean;
  action?: () => void;
  /** Submenu items. */
  items?: MenuItem[];
  /** Draw a separator above this item. */
  separator?: boolean;
}

export interface Menu {
  id: string;
  label: string;
  items: MenuItem[];
}

/** What the menus show. */
export interface MenuState {
  sessions: SessionSummary[];
  sid: string | null;
  openPanes: ReadonlySet<string>;
  connected: boolean;
  direction: Direction;
  theme: Theme;
  /** Docs site root, ending in "/". */
  docsUrl: string;
  /** What the run items may do now. */
  run: RunMenuState;
  /** What the editing items may do now. */
  edit: EditMenuState;
  surveyRegion: boolean;
  /** Diagram text size, one of TEXT_SIZES. */
  textSize: number;
  /** The selected step has an output the echogram pane may draw (the eye icon's rule). */
  echogramSelected: boolean;
}

export interface RunMenuState {
  /** A valid session is open and no run is active. */
  canRun: boolean;
  /** canRun, and a step or a sub-recipe is selected. */
  canRunSelected: boolean;
  /** canRun, and a step is selected. */
  canRunStep: boolean;
  /** A run is going. */
  isActive: boolean;
  /** Cancel was asked for and the run is still going. */
  isCancelling: boolean;
}

export interface EditMenuState {
  /** The session has unsaved edits. */
  dirty: boolean;
  /** Revert has something to discard (see `canRevert` in api/models). */
  revertable: boolean;
  /** YAML typing waits to be sent; Save sends it first. */
  typing: boolean;
  canUndo: boolean;
  canRedo: boolean;
  /** The session's `history.undo_kind` and `redo_kind`. */
  undoKind: string | null;
  redoKind: string | null;
  /** Edits a restart could not restore (`history.note`), shown on Undo. */
  note: string | null;
}

/** What the menus do. */
export interface Commands {
  openRecipe: () => void;
  openSession: (sid: string) => void;
  /** Delete the front session, closing its tab and removing its layers. */
  closeSession: () => void;
  save: () => void;
  saveAs: () => void;
  revert: () => void;
  /** Open the Export dialog for the front session. */
  exportRecipe: () => void;
  undo: () => void;
  redo: () => void;
  findStep: () => void;
  showPane: (id: PaneId) => void;
  togglePane: (id: PaneId) => void;
  /** Open a pane in a browser window of its own. */
  popoutPane: (id: PaneId) => void;
  /** Dock a popped out pane in the main window again. */
  returnPane: (id: PaneId) => void;
  toggleConnected: () => void;
  expandAll: () => void;
  collapseAll: () => void;
  toggleDirection: () => void;
  fit: () => void;
  resetLayout: () => void;
  toggleTheme: () => void;
  setTextSize: (size: number) => void;
  openUrl: (url: string) => void;
  showShortcuts: () => void;
  showAbout: () => void;
  dryRun: () => void;
  runAll: () => void;
  runToSelected: () => void;
  runSelectedOnly: () => void;
  forceRerunSelected: () => void;
  forceRerunAll: () => void;
  cancelRun: () => void;
  stopRun: () => void;
  showRunHistory: () => void;
  refreshPreview: () => void;
  toggleSurveyRegion: () => void;
  showEchogramForSelected: () => void;
}

export function milestoneTooltip(milestone: number): string {
  return `Arrives in milestone ${milestone}`;
}

/** The tooltip of an item: its own, else the milestone note for disabled items. */
export function itemTooltip(item: MenuItem): string | undefined {
  if (item.title) return item.title;
  if (!item.enabled && item.milestone !== undefined) return milestoneTooltip(item.milestone);
  return undefined;
}

/** The right click menu of a pane's tab: move it to a window of its own or back. */
export function tabMenuItems(id: PaneId, poppedOut: boolean, commands: Pick<Commands, 'popoutPane' | 'returnPane'>): MenuItem[] {
  return poppedOut
    ? [{ id: 'return-pane', label: 'Return to Main Window', enabled: true, action: () => commands.returnPane(id) }]
    : [{ id: 'popout-pane', label: 'Open in New Window', enabled: true, action: () => commands.popoutPane(id) }];
}

function later(id: string, label: string, milestone: number, shortcut?: string): MenuItem {
  return { id, label, milestone, shortcut, enabled: false };
}

function sessionItems(state: MenuState, commands: Commands): MenuItem[] {
  if (state.sessions.length === 0) {
    return [{ id: 'recent-none', label: 'No sessions', enabled: false }];
  }
  return state.sessions.map((session) => ({
    id: `recent-${session.id}`,
    label: `${session.title} (${session.created.slice(0, 16).replace('T', ' ')})`,
    enabled: true,
    checked: session.id === state.sid,
    action: () => commands.openSession(session.id),
  }));
}

export function buildMenus(state: MenuState, commands: Commands): Menu[] {
  const hasSession = state.sid !== null;
  const { canRun, canRunSelected, canRunStep, isActive, isCancelling } = state.run;
  const edit = state.edit;
  const directionLabel = state.direction === 'RIGHT' ? 'left to right' : 'top to bottom';
  return [
    {
      id: 'file',
      label: 'File',
      items: [
        { id: 'open-recipe', label: 'Open Recipe', enabled: true, action: commands.openRecipe },
        later('new-recipe', 'New Recipe', 9),
        {
          id: 'recent-sessions',
          label: 'Recent Sessions',
          enabled: true,
          items: sessionItems(state, commands),
        },
        {
          id: 'save',
          label: 'Save',
          shortcut: 'Ctrl+S',
          enabled: hasSession && (edit.dirty || edit.typing),
          action: commands.save,
        },
        { id: 'save-as', label: 'Save As', shortcut: 'Ctrl+Shift+S', enabled: hasSession, action: commands.saveAs },
        { id: 'revert', label: 'Revert', enabled: hasSession && edit.revertable, action: commands.revert },
        { id: 'export', label: 'Export', enabled: hasSession, action: commands.exportRecipe },
        {
          id: 'close-session',
          label: 'Delete Session',
          enabled: hasSession,
          separator: true,
          action: commands.closeSession,
        },
      ],
    },
    {
      id: 'edit',
      label: 'Edit',
      items: [
        {
          id: 'undo',
          label: historyLabel('Undo', edit.canUndo ? edit.undoKind : null),
          shortcut: 'Ctrl+Z',
          enabled: hasSession && edit.canUndo,
          title: (hasSession && edit.note) || undefined,
          action: commands.undo,
        },
        {
          id: 'redo',
          label: historyLabel('Redo', edit.canRedo ? edit.redoKind : null),
          shortcut: 'Ctrl+Y',
          enabled: hasSession && edit.canRedo,
          action: commands.redo,
        },
        later('delete', 'Delete', 9, 'Delete'),
        later('rename-step', 'Rename Step', 9),
        {
          id: 'find-step',
          label: 'Find Step',
          shortcut: 'Ctrl+F',
          enabled: hasSession,
          separator: true,
          action: commands.findStep,
        },
      ],
    },
    {
      id: 'recipe',
      label: 'Recipe',
      items: [
        later('add-step', 'Add Step', 9),
        later('add-custom-step', 'Add Custom Step', 9),
        later('add-sub-recipe', 'Add Sub-recipe', 9),
        {
          id: 'recipe-inputs',
          label: 'Recipe Inputs',
          enabled: true,
          separator: true,
          action: () => commands.showPane('inputs'),
        },
        {
          id: 'run-settings',
          label: 'Run Settings',
          enabled: true,
          action: () => commands.showPane('runSettings'),
        },
      ],
    },
    {
      id: 'run',
      label: 'Run',
      items: [
        { id: 'dry-run', label: 'Dry Run', enabled: hasSession, action: commands.dryRun },
        { id: 'run-all', label: 'Run All', enabled: canRun, action: commands.runAll },
        {
          id: 'run-to-selected',
          label: 'Run to Selected',
          shortcut: 'Ctrl+Enter',
          enabled: canRunSelected,
          action: commands.runToSelected,
        },
        {
          id: 'run-selected-only',
          label: 'Run Selected Only',
          shortcut: 'Ctrl+Shift+Enter',
          enabled: canRunStep,
          action: commands.runSelectedOnly,
        },
        {
          id: 'force-rerun-selected',
          label: 'Force Rerun Selected',
          enabled: canRunStep,
          action: commands.forceRerunSelected,
        },
        { id: 'force-rerun-all', label: 'Force Rerun All', enabled: canRun, action: commands.forceRerunAll },
        { id: 'cancel', label: 'Cancel', enabled: isActive, action: commands.cancelRun },
        { id: 'stop-now', label: 'Stop Now', enabled: isCancelling, action: commands.stopRun },
        {
          id: 'run-history',
          label: 'Run History',
          enabled: true,
          separator: true,
          action: commands.showRunHistory,
        },
      ],
    },
    {
      id: 'view',
      label: 'View',
      items: [
        {
          id: 'connected',
          label: 'Highlight Connected',
          enabled: true,
          checked: state.connected,
          action: commands.toggleConnected,
        },
        {
          id: 'direction',
          label: `Layout Direction: ${directionLabel}`,
          enabled: true,
          action: commands.toggleDirection,
        },
        { id: 'expand-all', label: 'Expand All', enabled: hasSession, action: commands.expandAll },
        { id: 'collapse-all', label: 'Collapse All', enabled: hasSession, action: commands.collapseAll },
        { id: 'fit', label: 'Fit', shortcut: 'F', enabled: true, action: commands.fit },
        {
          id: 'text-size',
          label: 'Diagram Text Size',
          enabled: true,
          items: TEXT_SIZES.map((size) => ({
            id: `text-size-${Math.round(size * 100)}`,
            label: `${Math.round(size * 100)}%`,
            enabled: true,
            checked: state.textSize === size,
            action: () => commands.setTextSize(size),
          })),
        },
        {
          id: 'theme',
          label: 'Light Theme',
          enabled: true,
          checked: state.theme === 'light',
          separator: true,
          action: commands.toggleTheme,
        },
        { id: 'reset-layout', label: 'Reset Layout', enabled: true, action: commands.resetLayout },
        ...PANES.map((pane, index) => ({
          id: `pane-${pane.id}`,
          label: pane.title,
          enabled: true,
          checked: state.openPanes.has(pane.id),
          separator: index === 0,
          action: () => commands.togglePane(pane.id),
        })),
        {
          id: 'echogram-window',
          label: 'Echogram in New Window',
          enabled: true,
          separator: true,
          action: () => commands.popoutPane('echogram'),
        },
      ],
    },
    {
      id: 'cache',
      label: 'Cache',
      items: [
        { id: 'refresh-preview', label: 'Refresh Preview', enabled: hasSession, action: commands.refreshPreview },
        later('explain-miss', 'Explain Miss for Selected', 7),
        {
          id: 'show-echogram',
          label: 'Show Selected in Echogram',
          enabled: hasSession && state.echogramSelected,
          action: commands.showEchogramForSelected,
        },
        {
          id: 'survey-region',
          label: 'Show Survey Backed Region',
          enabled: true,
          checked: state.surveyRegion,
          action: commands.toggleSurveyRegion,
        },
      ],
    },
    {
      id: 'help',
      label: 'Help',
      items: [
        {
          id: 'op-reference',
          label: 'Op Reference',
          enabled: true,
          action: () => commands.openUrl(opsUrl(state.docsUrl)),
        },
        {
          id: 'docs',
          label: 'Recipe Manager Docs',
          enabled: true,
          action: () => commands.openUrl(state.docsUrl),
        },
        {
          id: 'shortcuts',
          label: 'Keyboard Shortcuts',
          enabled: true,
          separator: true,
          action: commands.showShortcuts,
        },
        { id: 'about', label: 'About', enabled: true, action: commands.showAbout },
      ],
    },
  ];
}
