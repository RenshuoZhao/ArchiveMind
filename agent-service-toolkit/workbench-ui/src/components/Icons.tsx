export type IconName =
  | 'tick'
  | 'file'
  | 'check'
  | 'search'
  | 'people'
  | 'folder'
  | 'audit'
  | 'settings'
  | 'plus'
  | 'refresh'
  | 'chevron'
  | 'back'
  | 'logout'
  | 'menu'
  | 'close'
  | 'eye'
  | 'download';

const ICON_PATHS: Record<IconName, string> = {
  tick: 'm5 12 4 4 10-10',
  file: 'M7 3h7l5 5v13H5V3h2m7 0v6h5M8 13h8M8 17h6',
  check: 'm8 12 3 3 5-6M9 3h6l1 2h4v16H4V5h4z',
  search: 'm20 20-5-5M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0',
  people: 'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75',
  folder: 'M3 7V4h6l2 3h10v13H3V7Z',
  audit: 'M4 4h16v16H4zM8 8h8M8 12h8M8 16h5',
  settings: 'M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1m8.6 8.6 2.1 2.1M5.6 18.4l2.1-2.1m8.6-8.6 2.1-2.1M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
  plus: 'M12 5v14M5 12h14',
  refresh: 'M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 12-1l2 6M4 12l2 6a7 7 0 0 0 12-1',
  chevron: 'm9 5 7 7-7 7',
  back: 'm15 5-7 7 7 7',
  logout: 'M9 4H4v16h5M14 8l4 4-4 4m-5-4h10',
  menu: 'M4 6h16M4 12h16M4 18h16',
  close: 'm6 6 12 12M6 18 18 6',
  eye: 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12m13 0a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  download: 'M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5',
};

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d={ICON_PATHS[name] || ICON_PATHS.file} />
    </svg>
  );
}
