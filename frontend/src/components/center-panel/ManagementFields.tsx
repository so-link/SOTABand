import { useState, type ReactNode } from 'react'
import * as Tooltip from '@radix-ui/react-tooltip'
import { CircleHelp } from 'lucide-react'

import { field } from './management-style'

export function Hint({ text, children }: { text: string; children?: ReactNode }) {
  return (
    <Tooltip.Provider delayDuration={220}>
      <Tooltip.Root>
        <Tooltip.Trigger asChild>
          {children ?? (
            <button
              type="button"
              aria-label="查看说明"
              className="inline-flex cursor-help text-maia-text-muted hover:text-maia-accent focus-visible:text-maia-accent"
            >
              <CircleHelp size={13} />
            </button>
          )}
        </Tooltip.Trigger>
        <Tooltip.Portal>
          <Tooltip.Content
            side="top"
            sideOffset={6}
            collisionPadding={12}
            className="z-[1500] max-w-[min(18rem,80vw)] rounded-lg border border-maia-border bg-maia-surface px-3 py-2 text-xs leading-relaxed text-maia-text shadow-lg"
          >
            {text}
          </Tooltip.Content>
        </Tooltip.Portal>
      </Tooltip.Root>
    </Tooltip.Provider>
  )
}

type LabelProps = { label: string; hint?: string }

export function Field({ label, hint, children }: LabelProps & { children: ReactNode }) {
  return (
    <label title={hint} className="flex min-w-0 flex-col gap-1 text-[12px] text-maia-text-secondary">
      {hint ? (
        <Hint text={hint}>
          <span tabIndex={0} className="inline-flex w-fit cursor-help items-center gap-1">
            {label}
            <CircleHelp size={12} className="text-maia-text-muted" />
          </span>
        </Hint>
      ) : (
        label
      )}
      {children}
    </label>
  )
}

export function Select<T extends string>({
  label,
  hint,
  names,
  value,
  options,
  onChange,
}: LabelProps & {
  names?: Partial<Record<T, string>>
  value: T
  options: readonly T[]
  onChange: (value: T) => void
}) {
  return (
    <Field label={label} hint={hint}>
      <select className={field} value={value} onChange={(e) => onChange(e.target.value as T)}>
        {options.map((v) => (
          <option key={v} value={v}>
            {names?.[v] ?? v}
          </option>
        ))}
      </select>
    </Field>
  )
}

export function Strings({
  label,
  hint,
  placeholder,
  value,
  onChange,
}: LabelProps & {
  placeholder?: string
  value: string[]
  onChange: (values: string[]) => void
}) {
  const [editing, setEditing] = useState<string | null>(null)
  return (
    <Field label={label} hint={hint}>
      <input
        className={field}
        placeholder={placeholder ?? '多个值用逗号分隔'}
        value={editing ?? value.join(', ')}
        onBlur={() => setEditing(null)}
        onChange={(e) => {
          setEditing(e.target.value)
          onChange([
            ...new Set(
              e.target.value
                .split(/[,，]/)
                .map((s) => s.trim())
                .filter(Boolean),
            ),
          ])
        }}
      />
    </Field>
  )
}

export function NumberField({
  label,
  hint,
  value,
  onChange,
  min = 0,
}: LabelProps & {
  value: number
  onChange: (n: number) => void
  min?: number
}) {
  return (
    <Field label={label} hint={hint}>
      <input
        type="number"
        min={min}
        className={field}
        value={value}
        onChange={(e) => onChange(Math.max(min, Math.trunc(Number(e.target.value))))}
      />
    </Field>
  )
}
