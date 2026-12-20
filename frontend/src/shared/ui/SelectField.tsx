import { useEffect, useState } from 'react'
import * as Select from '@radix-ui/react-select'
import { Check, ChevronDown, ChevronUp, type LucideIcon } from 'lucide-react'
import './select.css'

interface Option {
  value: string
  label: string
  detail?: string
  icon?: LucideIcon
}

interface Props {
  label: string
  options: Option[]
  value?: string
  defaultValue?: string
  onChange?: (value: string) => void
  name?: string
  className?: string
  placeholder?: string
  triggerLabel?: string
  icon?: LucideIcon
  disabled?: boolean
}

export function SelectField({ label, options, value, defaultValue, onChange, name, className = '',
  placeholder, icon, disabled, triggerLabel }: Props) {
  const [trigger, setTrigger] = useState<HTMLButtonElement | null>(null)
  const initialValue = defaultValue ?? options[0]?.value ?? ''
  const [localValue, setLocalValue] = useState(initialValue)
  const current = value ?? localValue
  const selected = options.find(option => option.value === current) ?? (value === undefined ? options[0] : undefined)
  const CurrentIcon = selected?.icon ?? icon
  const selectedKey = selected ? 'v-' + selected.value : ''

  useEffect(() => {
    const form = trigger?.form
    if (!form || value !== undefined) return
    const reset = () => setLocalValue(initialValue)
    form.addEventListener('reset', reset)
    return () => form.removeEventListener('reset', reset)
  }, [initialValue, value, trigger])

  return <>
    {name && <input type="hidden" name={name} value={selected?.value ?? ''} />}
    <Select.Root value={selectedKey} disabled={disabled || !options.length}
      onValueChange={key => {
        const next = key.slice(2)
        if (value === undefined) setLocalValue(next)
        onChange?.(next)
      }}>
      <Select.Trigger ref={setTrigger} className={'select-trigger ' + className}
        aria-label={label + (selected ? ', ' + [selected.label, selected.detail].filter(Boolean).join(' ') : '')}>
        {CurrentIcon && <CurrentIcon className="select-leading" size={17} />}
        <span className="select-caption">{triggerLabel ?? selected?.label ?? placeholder ?? label}</span>
        {selected?.detail && <span className="select-detail">{selected.detail}</span>}
        <ChevronDown className="select-chevron" size={15} />
      </Select.Trigger>
      <Select.Portal container={trigger?.closest('dialog') ?? undefined}>
        <Select.Content position="popper" align="start" sideOffset={6} collisionPadding={8}
          className={'select-popup' + (selected?.detail ? ' detailed' : '')}
          aria-label={label}>
          <Select.ScrollUpButton className="select-scroll"><ChevronUp size={14} /></Select.ScrollUpButton>
          <Select.Viewport className="select-options">
            {options.map(({ value: optionValue, label: text, detail, icon: Icon }) =>
              <Select.Item className="select-option" key={optionValue} value={'v-' + optionValue} textValue={text}>
                {Icon && <span className="option-icon"><Icon size={18} /></span>}
                <span className="option-copy">
                  <Select.ItemText>{text}{detail && <> <small>{detail}</small></>}</Select.ItemText>
                </span>
                <Select.ItemIndicator className="select-check"><Check size={16} /></Select.ItemIndicator>
              </Select.Item>)}
          </Select.Viewport>
          <Select.ScrollDownButton className="select-scroll"><ChevronDown size={14} /></Select.ScrollDownButton>
        </Select.Content>
      </Select.Portal>
    </Select.Root>
  </>
}
