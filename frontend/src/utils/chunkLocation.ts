import type { RetrievedChunk } from '@/types/chat';

// HTML 的序号表示章节，Excel 的序号表示工作表。旧索引可能只提供页码。
export function chunkLocation(chunk: RetrievedChunk): string {
  const number = chunk.page_number;
  const section = chunk.section_id === 'page:' + number ? '' : chunk.section_id?.trim();
  switch (chunk.file_type?.toUpperCase()) {
    case 'HTML':
      return section ? '章节 ' + section : number ? '第 ' + number + ' 节' : '';
    case 'EXCEL':
      return section || number ? '工作表 ' + (section || number) : '';
    default:
      return number ? '第 ' + number + ' 页' : '';
  }
}
