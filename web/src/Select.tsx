import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from 'react';
import { Check, ChevronDown } from 'lucide-react';

// `marker` sits after the label (for example an attention count) and must name itself for
// screen readers; the trigger's `marker` joins its description.
type Option = { value: string; label: string; description?: string; marker?: ReactNode };

export function Select({
  label,
  value,
  options,
  onChange,
  placement = 'down',
  className = '',
  displayValue,
  disabled = false,
  marker,
}: {
  label: string;
  value: string;
  options: Option[];
  onChange: (value: string) => void;
  placement?: 'up' | 'down';
  className?: string;
  displayValue?: string;
  disabled?: boolean;
  marker?: ReactNode;
}) {
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [position, setPosition] = useState({ direction: placement, height: 260 });
  const selected = Math.max(
    0,
    options.findIndex((option) => option.value === value),
  );
  useLayoutEffect(() => {
    if (!open || !root.current) return;
    const rect = root.current.getBoundingClientRect();
    let top = 12,
      bottom = window.innerHeight - 12;
    for (let parent = root.current.parentElement; parent; parent = parent.parentElement) {
      if (!/(auto|scroll|hidden|clip)/.test(getComputedStyle(parent).overflowY)) continue;
      const bounds = parent.getBoundingClientRect();
      top = Math.max(top, bounds.top + 8);
      bottom = Math.min(bottom, bounds.bottom - 8);
    }
    const above = rect.top - top,
      below = bottom - rect.bottom;
    const desired = Math.min(260, options.length * 48 + 10);
    const direction =
      placement === 'down'
        ? below < desired && above > below
          ? 'up'
          : 'down'
        : above < desired && below > above
          ? 'down'
          : 'up';
    setPosition({
      direction,
      height: Math.max(48, Math.min(260, (direction === 'up' ? above : below) - 10)),
    });
  }, [open, placement, options.length]);
  useEffect(() => {
    if (disabled || !options.length) setOpen(false);
  }, [disabled, options.length]);
  useEffect(() => {
    if (!open) return;
    root.current?.querySelector<HTMLButtonElement>(`[data-index="${active}"]`)?.focus();
  }, [open, active]);
  useEffect(() => {
    if (!open) return;
    const dismiss = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('pointerdown', dismiss);
    return () => document.removeEventListener('pointerdown', dismiss);
  }, [open]);
  const choose = (index: number) => {
    onChange(options[index].value);
    setOpen(false);
    trigger.current?.focus();
  };
  const keyboard = (event: KeyboardEvent) => {
    if (disabled || !options.length) return;
    if (event.key === 'Escape' && open) {
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      event.stopPropagation();
      setActive(
        open
          ? (active + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length
          : selected,
      );
      setOpen(true);
    } else if ((event.key === 'Home' || event.key === 'End') && open) {
      event.preventDefault();
      setActive(event.key === 'Home' ? 0 : options.length - 1);
    } else if (event.key === 'Tab' && open) {
      setOpen(false);
      trigger.current?.focus();
    }
  };
  return (
    <div
      ref={root}
      className={`custom-select ${className} ${open ? 'is-open' : ''}`}
      onKeyDown={keyboard}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false);
      }}
    >
      <button
        ref={trigger}
        type="button"
        disabled={disabled || !options.length}
        className="select-trigger"
        aria-label={label}
        aria-describedby={marker ? `${id}-value ${id}-marker` : `${id}-value`}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        onClick={() => {
          setActive(selected);
          setOpen(!open);
        }}
      >
        <span id={`${id}-value`}>{displayValue ?? options[selected]?.label ?? 'Unavailable'}</span>
        {marker && (
          <span id={`${id}-marker`} className="select-marker">
            {marker}
          </span>
        )}
        <ChevronDown size={13} />
      </button>
      {open && (
        <div
          id={id}
          role="listbox"
          aria-label={label}
          className={`select-menu ${position.direction}`}
          style={{ maxHeight: position.height }}
        >
          {options.map((option, index) => (
            <button
              key={option.value}
              type="button"
              role="option"
              aria-selected={option.value === value}
              tabIndex={index === active ? 0 : -1}
              data-index={index}
              onClick={() => choose(index)}
              className="select-option"
            >
              <span>
                <strong>{option.label}</strong>
                {option.description && <small>{option.description}</small>}
              </span>
              {option.marker && <span className="select-option-marker">{option.marker}</span>}
              {option.value === value && <Check size={14} />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
