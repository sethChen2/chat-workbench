/** Inline 1.5px stroke icons. Kept local so the app ships no icon-font/CSP surface. */
export type IconName =
  | 'layers'
  | 'archive'
  | 'chat'
  | 'chevron'
  | 'shield'
  | 'check'
  | 'alert'
  | 'search'
  | 'close'
  | 'eye'
  | 'eyeOff'
  | 'key'
  | 'folder'
  | 'database'
  | 'trash'
  | 'refresh'
  | 'export'

const PATHS: Record<IconName, React.JSX.Element> = {
  layers: (
    <>
      <path d="M12 3.2 3.4 7.4 12 11.6l8.6-4.2L12 3.2Z" />
      <path d="m3.4 12 8.6 4.2 8.6-4.2" />
      <path d="m3.4 16.6 8.6 4.2 8.6-4.2" />
    </>
  ),
  archive: (
    <>
      <rect x="3.4" y="4.2" width="17.2" height="4" rx="1.4" />
      <path d="M5 8.2v10.2a1.6 1.6 0 0 0 1.6 1.6h10.8a1.6 1.6 0 0 0 1.6-1.6V8.2" />
      <path d="M9.8 12.6h4.4" />
    </>
  ),
  chat: (
    <>
      <path d="M20.2 12.3c0 3.6-3.7 6.5-8.2 6.5-1 0-2-.1-2.9-.4L4.6 20l1.1-3.3A6.2 6.2 0 0 1 3.8 12.3c0-3.6 3.7-6.5 8.2-6.5s8.2 2.9 8.2 6.5Z" />
      <path d="M9 11.9h.01M12.8 11.9h.01M16.6 11.9h.01" />
    </>
  ),
  chevron: <path d="m9.5 5.8 6.2 6.2-6.2 6.2" />,
  shield: (
    <>
      <path d="M12 3.4 5.2 6v5.4c0 4.1 2.8 7.6 6.8 9.2 4-1.6 6.8-5.1 6.8-9.2V6L12 3.4Z" />
      <path d="m9.2 11.9 2 2 3.6-3.8" />
    </>
  ),
  check: <path d="m5 12.6 4.4 4.4L19 7.4" />,
  alert: (
    <>
      <path d="M12 4.6 2.9 19.4h18.2L12 4.6Z" />
      <path d="M12 10v3.9M12 16.6h.01" />
    </>
  ),
  search: (
    <>
      <circle cx="11" cy="11" r="6.4" />
      <path d="m15.8 15.8 4.2 4.2" />
    </>
  ),
  close: <path d="m6.4 6.4 11.2 11.2M17.6 6.4 6.4 17.6" />,
  eye: (
    <>
      <path d="M2.6 12S6.2 5.8 12 5.8 21.4 12 21.4 12 17.8 18.2 12 18.2 2.6 12 2.6 12Z" />
      <circle cx="12" cy="12" r="2.6" />
    </>
  ),
  eyeOff: (
    <>
      <path d="M4 4l16 16" />
      <path d="M9.6 5.9A9.7 9.7 0 0 1 12 5.6c5.8 0 9.4 6.4 9.4 6.4a17 17 0 0 1-2.9 3.6" />
      <path d="M6.3 8.3A17.6 17.6 0 0 0 2.6 12S6.2 18.4 12 18.4a9.3 9.3 0 0 0 3.3-.6" />
      <path d="M10.2 10.3a2.6 2.6 0 0 0 3.5 3.5" />
    </>
  ),
  key: (
    <>
      <circle cx="8.4" cy="15.6" r="3.5" />
      <path d="m11 13 8-8M17.2 4.2l2.6 2.6M14.4 7l2.6 2.6" />
    </>
  ),
  folder: (
    <>
      <path d="M3.4 7.2a1.6 1.6 0 0 1 1.6-1.6h3.6l1.9 2.2h7.5a1.6 1.6 0 0 1 1.6 1.6v8.2a1.6 1.6 0 0 1-1.6 1.6H5a1.6 1.6 0 0 1-1.6-1.6V7.2Z" />
    </>
  ),
  database: (
    <>
      <ellipse cx="12" cy="6" rx="7.2" ry="2.8" />
      <path d="M4.8 6v12c0 1.55 3.22 2.8 7.2 2.8s7.2-1.25 7.2-2.8V6" />
      <path d="M4.8 12c0 1.55 3.22 2.8 7.2 2.8s7.2-1.25 7.2-2.8" />
    </>
  ),
  trash: (
    <>
      <path d="M4.4 6.8h15.2M9.4 6.8V4.6h5.2v2.2" />
      <path d="M6.4 6.8 7.3 20h9.4l.9-13.2M10.4 10.6v5.6M13.6 10.6v5.6" />
    </>
  ),
  refresh: (
    <>
      <path d="M20 12a8 8 0 0 1-13.7 5.6M4 12a8 8 0 0 1 13.7-5.6" />
      <path d="M17.9 3.6v3.4h-3.4M6.1 20.4V17h3.4" />
    </>
  ),
  export: (
    <>
      <path d="M12 4v10" />
      <path d="m8 10.4 4 4 4-4" />
      <path d="M5 19.4h14" />
    </>
  )
}

interface Props {
  name: IconName
  size?: number
  className?: string
}

export function Icon({ name, size = 16, className }: Props): React.JSX.Element {
  return (
    <svg
      className={className ? `icon ${className}` : 'icon'}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {PATHS[name]}
    </svg>
  )
}
