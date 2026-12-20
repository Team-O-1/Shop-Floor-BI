import { useEffect, useRef, type ReactNode } from 'react'
import { X } from 'lucide-react'

interface Props {
  title: string
  mode?: 'drawer' | 'large' | 'compact'
  children: ReactNode
  onClose: () => void
  resetKey?: string
}
export function Modal({ title, mode, children, onClose, resetKey }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const body = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const node = dialog.current!
    node.showModal()
    return () => node.close()
  }, [])
  useEffect(() => { body.current?.scrollTo(0, 0) }, [resetKey])
  return <dialog aria-labelledby="modal-title" className={mode} ref={dialog}
    onCancel={e => { e.preventDefault(); onClose() }}
    onClick={e => { if (e.target === e.currentTarget) onClose() }}>
    <div className="modal-inner">
      <header>
        <h2 id="modal-title">{title}</h2>
        <button className="icon-button" type="button" onClick={onClose} aria-label="Закрыть"><X size={20} /></button>
      </header>
      <div className="modal-content" ref={body}>{children}</div>
    </div>
  </dialog>
}
