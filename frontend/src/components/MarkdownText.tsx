import React from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkCjkFriendly from 'remark-cjk-friendly';

/**
 * 채팅 답변을 마크다운으로 렌더한다.
 * - remark-gfm: 표·취소선·체크 목록
 * - remark-breaks: 줄바꿈 한 번도 화면에서 줄을 바꿈 (예전 pre-wrap 표시와 같게)
 * - remark-cjk-friendly: `**『양초의 과학』**은` 처럼 강조 기호 뒤에 한글 조사가 붙어도 굵게 표시
 * - 답변 안의 raw HTML 은 그리지 않는다 (react-markdown 기본값, rehype-raw 미사용)
 * - 링크는 새 창으로 연다
 * 마크다운 기호가 없는 평범한 답변은 문단으로만 나뉘어 예전과 같게 보인다.
 */
const MarkdownText: React.FC<{ text: string }> = ({ text }) => (
    <div className="md-answer">
        <ReactMarkdown
            remarkPlugins={[remarkGfm, remarkCjkFriendly, remarkBreaks]}
            components={{
                a: ({ href, children }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>,
            }}
        >
            {text}
        </ReactMarkdown>
    </div>
);

export default MarkdownText;
