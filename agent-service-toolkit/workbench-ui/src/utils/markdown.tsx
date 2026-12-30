import React from 'react';

function renderInline(text: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const regex = /(\*\*(.+?)\*\*|`([^`]+)`)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;
  while ((match = regex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    if (match[2] !== undefined) {
      nodes.push(<strong key={`b-${key++}`}>{match[2]}</strong>);
    } else if (match[3] !== undefined) {
      nodes.push(<code key={`c-${key++}`}>{match[3]}</code>);
    }
    lastIndex = regex.lastIndex;
  }
  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

export function MarkdownContent({ raw }: { raw: string }) {
  const lines = String(raw ?? '').split('\n');
  const blocks: React.ReactNode[] = [];
  let listType: 'ul' | 'ol' | null = null;
  let listItems: React.ReactNode[] = [];
  let inCode = false;
  let codeLines: string[] = [];
  let key = 0;

  const flushList = () => {
    if (!listType) return;
    if (listType === 'ol') {
      blocks.push(<ol key={`ol-${key++}`}>{listItems}</ol>);
    } else {
      blocks.push(<ul key={`ul-${key++}`}>{listItems}</ul>);
    }
    listType = null;
    listItems = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim().startsWith('```')) {
      flushList();
      if (inCode) {
        blocks.push(<pre key={`pre-${key++}`}>{codeLines.join('\n')}</pre>);
        codeLines = [];
        inCode = false;
      } else {
        inCode = true;
      }
      continue;
    }
    if (inCode) {
      codeLines.push(line);
      continue;
    }

    if (line.trim().startsWith('|') && lines[i + 1]?.match(/^\s*\|?[\s:|-]+\|\s*$/)) {
      flushList();
      const splitCells = (row: string) =>
        row
          .trim()
          .replace(/^\||\|$/g, '')
          .split('|')
          .map((v) => renderInline(v.trim()));
      const headers = splitCells(line);
      i++;
      const bodyRows: React.ReactNode[][] = [];
      while (lines[i + 1]?.trim().startsWith('|')) {
        i++;
        bodyRows.push(splitCells(lines[i]));
      }
      blocks.push(
        <div className="table-wrap" key={`tbl-${key++}`}>
          <table>
            <thead>
              <tr>
                {headers.map((c, idx) => (
                  <th key={idx}>{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {bodyRows.map((cells, rIdx) => (
                <tr key={rIdx}>
                  {cells.map((c, cIdx) => (
                    <td key={cIdx}>{c}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    const ordered = /^\s*\d+[.)]\s+/.test(line);
    const bullet = /^\s*[-*]\s+/.test(line);
    if (ordered || bullet) {
      const want = ordered ? 'ol' : 'ul';
      if (listType && listType !== want) flushList();
      listType = want;
      listItems.push(
        <li key={`li-${key++}`}>{renderInline(line.replace(/^\s*(?:[-*]|\d+[.)])\s+/, ''))}</li>,
      );
      continue;
    }

    flushList();
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      if (heading[1].length <= 2) {
        blocks.push(<h3 key={`h-${key++}`}>{renderInline(heading[2])}</h3>);
      } else {
        blocks.push(<h4 key={`h-${key++}`}>{renderInline(heading[2])}</h4>);
      }
    } else if (line.trim()) {
      blocks.push(<p key={`p-${key++}`}>{renderInline(line)}</p>);
    }
  }

  flushList();
  if (inCode) {
    blocks.push(<pre key={`pre-${key++}`}>{codeLines.join('\n')}</pre>);
  }
  return <>{blocks}</>;
}
