import type { ComponentProps, Dispatch, ReactNode, RefObject, SetStateAction } from 'react';
import type { Select } from '../Select';
import type { AttentionCounts } from '../attention';
import type { Experiment, Project, Status } from '../types';
import type { currentReport, availableReports } from '../reports';
import type { Theme, ThemePreference } from '../theme';

type SetState<T> = Dispatch<SetStateAction<T>>;
export type Page = 'experiments' | 'settings' | 'memory';

// The slice of App state and handlers the extracted views read; each view picks what it uses.
export interface ViewProps {
  act: (fn: () => Promise<void>) => Promise<boolean>;
  answer: string;
  appearance: ReactNode;
  autopilotActive: boolean;
  brief: string;
  busy: boolean;
  changePreference: (value: ThemePreference) => void;
  choose: (id: string) => void;
  compactViews: boolean;
  // Attention per project id: needs you, unread reports, Autopilot notices.
  counts: Map<string, AttentionCounts>;
  completed: Experiment[];
  contractFourProject: boolean;
  conversationOpen: boolean;
  currentProject: Project | undefined;
  deleting: { eid: string; requestId: string } | null;
  effort: string;
  // How many items need the owner outside the view on screen.
  elsewhere: number;
  error: string | null;
  executorOnline: boolean;
  exp: Experiment | undefined;
  experiments: Experiment[];
  // The needs-you kind a push deep link asked to focus, until the page has scrolled to it.
  focusAttention: string | null;
  markReportSeen: (exp: Experiment, version: number) => Promise<void>;
  mobileNavigation: boolean;
  modalRef: RefObject<HTMLElement | null>;
  model: string;
  navOpen: boolean;
  navRef: RefObject<HTMLElement | null>;
  note: string;
  offline: boolean;
  otherProjectNeedsYou: boolean;
  page: Page;
  projectId: string;
  projectOptions: ComponentProps<typeof Select>['options'];
  referenceId: string;
  reload: () => Promise<void>;
  report: ReturnType<typeof currentReport>;
  reportOptions: ReturnType<typeof availableReports>;
  researchLoopInputError: string | null;
  setAnswer: SetState<string>;
  setAuth: SetState<boolean | null>;
  setAutopilotActive: SetState<boolean>;
  setBrief: SetState<string>;
  setCancelTarget: SetState<Experiment | null>;
  setConversationOpen: SetState<boolean>;
  setCreating: SetState<boolean>;
  setCreatingProject: SetState<boolean>;
  setDeleteTarget: SetState<Experiment | null>;
  setEffort: SetState<string>;
  setError: SetState<string | null>;
  setFocusAttention: SetState<string | null>;
  setModel: SetState<string>;
  setNavOpen: SetState<boolean>;
  setNote: SetState<string>;
  setPage: SetState<Page>;
  setProjectId: SetState<string>;
  setProjectSettingsOpen: SetState<boolean>;
  setReferenceId: SetState<string>;
  setReportChoice: SetState<string | null>;
  setSelected: SetState<string | null>;
  setStatus: SetState<Status | null>;
  setTab: SetState<string>;
  setToken: SetState<string>;
  setWorkspaceMode: SetState<string>;
  stageExecutionAvailable: boolean;
  status: Status | null;
  tab: string;
  theme: Theme;
  token: string;
  workspaceMode: string;
}
