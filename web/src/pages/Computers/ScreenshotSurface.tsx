import { useState, type KeyboardEvent, type MouseEvent, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';

export type ScreenshotInput =
  | { type: 'click'; x: number; y: number; button?: 'right' }
  | { type: 'key'; key: string; modifiers: ('ctrl' | 'shift' | 'alt' | 'meta')[] }
  | { type: 'text'; text: string };

type SendInput = (input: ScreenshotInput) => void;

function clickAt(event: MouseEvent<HTMLImageElement>, onInput: SendInput, right = false) {
  const img = event.currentTarget;
  const box = img.getBoundingClientRect();
  if (!img.naturalWidth || !img.naturalHeight || !box.width || !box.height) return;
  // object-contain letterboxes the frame. Clicks in the margins have no remote pixel.
  const scale = Math.min(box.width / img.naturalWidth, box.height / img.naturalHeight);
  const x = Math.floor((event.clientX - box.left - (box.width - img.naturalWidth * scale) / 2) / scale);
  const y = Math.floor((event.clientY - box.top - (box.height - img.naturalHeight * scale) / 2) / scale);
  if (x < 0 || y < 0 || x >= img.naturalWidth || y >= img.naturalHeight) return;
  img.focus();
  onInput({ type: 'click', x, y, ...(right && { button: 'right' }) });
}

const REMOTE_KEY = /^(?:[a-z0-9]|Enter|Backspace|Escape|Delete|Insert|Home|End|PageUp|PageDown|Arrow(?:Up|Down|Left|Right)|F(?:[1-9]|1[0-2]))$/i;

function keyDown(event: KeyboardEvent, onInput: SendInput) {
  // Tab moves between browser controls. The text field below accepts composed text.
  if (event.nativeEvent.isComposing) return;
  const { key, ctrlKey, shiftKey, altKey, metaKey } = event;
  if ([...key].length === 1 && !metaKey && ((!ctrlKey && !altKey) || event.getModifierState('AltGraph'))) {
    event.preventDefault();
    onInput({ type: 'text', text: key });
  } else if (REMOTE_KEY.test(key)) {
    event.preventDefault();
    const modifiers: Extract<ScreenshotInput, { type: 'key' }>['modifiers'] = [];
    if (ctrlKey) modifiers.push('ctrl');
    if (shiftKey) modifiers.push('shift');
    if (altKey) modifiers.push('alt');
    if (metaKey) modifiers.push('meta');
    onInput({ type: 'key', key, modifiers });
  }
}

export function ScreenshotSurface({ picture, visible, control, label, onInput }: {
  picture: RefObject<HTMLImageElement | null>; visible: boolean; control: boolean; label: string; onInput: SendInput;
}) {
  return (
    <img ref={picture} alt={label} draggable={false} tabIndex={control ? 0 : undefined}
      className={cn('absolute inset-0 h-full w-full object-contain', visible ? 'visible' : 'invisible')}
      onClick={control ? (event) => clickAt(event, onInput) : undefined}
      onContextMenu={control ? (event) => { event.preventDefault(); clickAt(event, onInput, true); } : undefined}
      onKeyDown={control ? (event) => keyDown(event, onInput) : undefined} />
  );
}

export function ScreenshotText({ onInput }: { onInput: SendInput }) {
  const [text, setText] = useState('');
  const { t } = useTranslation();
  return (
    <form className="flex items-center gap-2" onSubmit={(event) => {
      event.preventDefault();
      if (!text) return;
      onInput({ type: 'text', text });
      setText('');
    }}>
      <Input value={text} onChange={(event) => setText(event.target.value)} maxLength={4096} autoComplete="off"
        aria-label={t('computer.cloud.remoteText')} placeholder={t('computer.cloud.remoteText')} />
      <Button type="submit" size="sm" disabled={!text}>{t('computer.cloud.sendText')}</Button>
      <Button type="button" size="sm" variant="outline" onClick={() => onInput({ type: 'key', key: 'Tab', modifiers: [] })}>Tab</Button>
    </form>
  );
}
