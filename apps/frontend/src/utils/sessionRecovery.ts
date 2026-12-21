const RECOVERY_KEY = 'pantrypilot-session-recovery';
const PENDING_CHAT_KEY = 'pantrypilot-pending-chat-recovery';
const RECOVERY_MAX_AGE_MS = 2 * 60 * 60 * 1000;

export function savePendingChatRecovery(userId: string, text: string): void {
  try {
    sessionStorage.setItem(
      PENDING_CHAT_KEY,
      JSON.stringify({ userId, text, capturedAt: Date.now() })
    );
  } catch (error) {
    logger.warn('Could not save pending chat input', error);
  }
}

export function takePendingChatRecovery(userId: string): string | undefined {
  try {
    const saved = sessionStorage.getItem(PENDING_CHAT_KEY);
    if (!saved) return undefined;
    const draft: unknown = JSON.parse(saved);
    if (
      typeof draft !== 'object' ||
      draft === null ||
      !('capturedAt' in draft) ||
      typeof draft.capturedAt !== 'number' ||
      Date.now() - draft.capturedAt > RECOVERY_MAX_AGE_MS
    ) {
      sessionStorage.removeItem(PENDING_CHAT_KEY);
      return undefined;
    }
    if (
      !('userId' in draft) ||
      draft.userId !== userId ||
      !('text' in draft) ||
      typeof draft.text !== 'string'
    )
      return undefined;
    sessionStorage.removeItem(PENDING_CHAT_KEY);
    return draft.text;
  } catch (error) {
    logger.warn('Could not read pending chat input', error);
    return undefined;
  }
}

/** Unsaved profile and memory state, including which editors must reopen. */
export interface ProfileRecoveryDraft {
  isEditing: boolean;
  formData: { firstName: string; lastName: string; username: string };
  preferencesData: UserPreferences;
  memoryEditing: boolean;
  memoryContent: string;
}

/** Pending instruction import, preserving edited steps and their insertion target. */
export interface PasteSplitRecoveryDraft {
  isOpen: boolean;
  targetIndex: number;
  candidateSteps: string[];
  originalContent: string;
}

interface EditorDrafts {
  profile: ProfileRecoveryDraft;
  pasteSplit: PasteSplitRecoveryDraft;
}

interface RecoverableField {
  formIndex: number;
  fieldIndex: number;
  value: string;
  checked?: boolean;
}

interface RecoverySnapshot {
  path: string;
  capturedAt: number;
  fields: RecoverableField[];
  userId?: string;
  recipeDraft?: RecipeCreate;
  editors?: Partial<EditorDrafts>;
}

let captureRecipeDraft: (() => RecipeCreate) | undefined;
const editorCaptures = new Map<
  keyof EditorDrafts,
  () => Partial<EditorDrafts>
>();

/** Register mounted non-form state; return undefined when no editor is pending. */
export function registerEditorDraft<K extends keyof EditorDrafts>(
  editor: K,
  capture: () => EditorDrafts[K] | undefined
): () => void {
  const captureSnapshot = () => ({ [editor]: capture() });
  editorCaptures.set(editor, captureSnapshot);
  return () => {
    if (editorCaptures.get(editor) === captureSnapshot)
      editorCaptures.delete(editor);
  };
}

/** Consume editor state only for its original route and known account. */
export function takeRecoveredEditorDraft<K extends keyof EditorDrafts>(
  editor: K,
  path: string,
  userId: string
): EditorDrafts[K] | undefined {
  const snapshot = readSnapshot(path, userId);
  const draft = snapshot?.editors?.[editor];
  if (!draft || !snapshot) return undefined;
  delete snapshot.editors?.[editor];
  saveSnapshot(snapshot);
  return draft;
}

/** Register the mounted recipe form's complete React state for expiry recovery. */
export function registerRecipeDraft(capture: () => RecipeCreate): () => void {
  captureRecipeDraft = capture;
  return () => {
    if (captureRecipeDraft === capture) captureRecipeDraft = undefined;
  };
}

function readSnapshot(path: string, userId?: string): RecoverySnapshot | null {
  try {
    const serialized = sessionStorage.getItem(RECOVERY_KEY);
    if (!serialized) return null;
    const snapshot = JSON.parse(serialized) as RecoverySnapshot;
    if (Date.now() - snapshot.capturedAt > RECOVERY_MAX_AGE_MS) {
      sessionStorage.removeItem(RECOVERY_KEY);
      return null;
    }
    return snapshot.path === path && snapshot.userId === userId
      ? snapshot
      : null;
  } catch (error) {
    logger.warn('Could not read saved session inputs', error);
    return null;
  }
}

function saveSnapshot(snapshot: RecoverySnapshot): void {
  try {
    if (
      snapshot.fields.length ||
      snapshot.recipeDraft ||
      Object.values(snapshot.editors ?? {}).some(Boolean)
    ) {
      sessionStorage.setItem(RECOVERY_KEY, JSON.stringify(snapshot));
    } else {
      sessionStorage.removeItem(RECOVERY_KEY);
    }
  } catch (error) {
    logger.warn('Could not save session inputs', error);
  }
}

/** Consume the recipe draft only on its original route and for its original user. */
export function takeRecoveredRecipeDraft(
  path: string,
  userId?: string
): RecipeCreate | undefined {
  const snapshot = readSnapshot(path, userId);
  if (!snapshot?.recipeDraft) return undefined;
  const draft = snapshot.recipeDraft;
  delete snapshot.recipeDraft;
  saveSnapshot(snapshot);
  return draft;
}

type RecoverableControl =
  HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;

function editableFields(form: HTMLFormElement): RecoverableControl[] {
  if (form.dataset.sessionRecovery === 'structured') return [];
  return Array.from(
    form.querySelectorAll<
      HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement
    >('input, textarea, select')
  ).filter((field) => {
    if (field instanceof HTMLInputElement) {
      return !['password', 'file', 'hidden', 'submit', 'button'].includes(
        field.type
      );
    }
    return true;
  });
}

/** Save recoverable inputs in this tab, bound to the expiring account. */
export function captureSessionRecovery(userId?: string): void {
  if (
    typeof document === 'undefined' ||
    typeof window === 'undefined' ||
    typeof sessionStorage === 'undefined'
  ) {
    return;
  }

  const fields = Array.from(document.forms).flatMap((form, formIndex) =>
    editableFields(form).map((field, fieldIndex) => ({
      formIndex,
      fieldIndex,
      value:
        field instanceof HTMLInputElement &&
        ['checkbox', 'radio'].includes(field.type)
          ? ''
          : field.value,
      ...(field instanceof HTMLInputElement &&
      ['checkbox', 'radio'].includes(field.type)
        ? { checked: field.checked }
        : {}),
    }))
  );

  const recipeDraft = captureRecipeDraft?.();
  const editors: Partial<EditorDrafts> = {};
  for (const capture of editorCaptures.values())
    Object.assign(editors, capture());
  if (
    fields.length === 0 &&
    !recipeDraft &&
    !Object.values(editors).some(Boolean)
  )
    return;
  const snapshot: RecoverySnapshot = {
    path: window.location.pathname + window.location.search,
    capturedAt: Date.now(),
    fields,
    userId,
    recipeDraft,
    editors,
  };
  saveSnapshot(snapshot);
}

/** Restore native controls for the current route/account; dispose on navigation or logout. */
export function restoreSessionRecovery(
  path: string,
  userId?: string,
  isCurrentSession: () => boolean = () => true
): () => void {
  if (
    typeof document === 'undefined' ||
    typeof window === 'undefined' ||
    typeof sessionStorage === 'undefined'
  ) {
    return () => {};
  }

  const snapshot = readSnapshot(path, userId);
  if (!snapshot || snapshot.fields.length === 0) return () => {};

  let disposed = false;
  const dispose = () => {
    disposed = true;
    observer.disconnect();
    window.clearTimeout(timeout);
  };
  const canRestore = () =>
    !disposed &&
    window.location.pathname + window.location.search === path &&
    isCurrentSession() &&
    readSnapshot(path, userId)?.capturedAt === snapshot.capturedAt;
  const restoredFields = new Set<string>();
  const clearRestoredFields = () => {
    const current = readSnapshot(path, userId);
    if (current?.capturedAt !== snapshot.capturedAt) return;
    current.fields = [];
    saveSnapshot(current);
  };
  const restore = () => {
    if (!canRestore()) {
      dispose();
      return;
    }
    const forms = Array.from(document.forms);
    for (const field of snapshot.fields) {
      if (!canRestore()) {
        dispose();
        return;
      }
      const fieldKey = `${field.formIndex}:${field.fieldIndex}`;
      if (restoredFields.has(fieldKey)) continue;
      const form = forms[field.formIndex];
      const element = form && editableFields(form)[field.fieldIndex];
      if (!element) continue;

      if (
        element instanceof HTMLInputElement &&
        typeof field.checked === 'boolean'
      ) {
        element.checked = field.checked;
        element.dispatchEvent(new Event('change', { bubbles: true }));
      } else if (
        element instanceof HTMLInputElement ||
        element instanceof HTMLTextAreaElement ||
        element instanceof HTMLSelectElement
      ) {
        const setter = Object.getOwnPropertyDescriptor(
          Object.getPrototypeOf(element),
          'value'
        )?.set;
        setter?.call(element, field.value);
        element.dispatchEvent(new Event('input', { bubbles: true }));
        element.dispatchEvent(new Event('change', { bubbles: true }));
      }
      restoredFields.add(fieldKey);
    }
    if (restoredFields.size === snapshot.fields.length) {
      clearRestoredFields();
      dispose();
    }
  };

  const observer = new MutationObserver(restore);
  const timeout = window.setTimeout(() => {
    if (canRestore()) clearRestoredFields();
    dispose();
  }, 30_000);
  observer.observe(document.body, { childList: true, subtree: true });
  restore();
  return dispose;
}
import type { RecipeCreate } from '../types/Recipe';
import type { UserPreferences } from '../types/UserPreferences';
import { logger } from '../lib/logger';
