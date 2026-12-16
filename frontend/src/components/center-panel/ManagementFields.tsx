import { useState, type ReactNode } from 'react'

import { field } from './management-style'

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="flex min-w-0 flex-col gap-1 text-[12px] text-maia-text-secondary">
      {label}
      {children}
    </label>
  )
}

export function Select<T extends string>({
  label,
  value,
  options,
  onChange,
}: {
  label: string
  value: T
  options: readonly T[]
  onChange: (value: T) => void
}) {
  return (
    <Field label={label}>
      <select className={field} value={value} onChange={(e) => onChange(e.target.value as T)}>
        {options.map((v) => (
          <option key={v} value={v}>
            {v}
          </option>
        ))}
      </select>
    </Field>
  )
}

export function Strings({
  label,
  value,
  onChange,
}: {
  label: string
  value: string[]
  onChange: (values: string[]) => void
}) {
  const [editing, setEditing] = useState<string | null>(null)
  return (
    <Field label={label}>
      <input
        className={field}
        placeholder="多个值用逗号分隔"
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
  value,
  onChange,
  min = 0,
}: {
  label: string
  value: number
  onChange: (n: number) => void
  min?: number
}) {
  return (
    <Field label={label}>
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
