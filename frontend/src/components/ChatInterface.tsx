import React, { useState, useRef, useEffect } from 'react';
import { createPortal } from 'react-dom';
import { Send, Loader2, RotateCcw, History, X } from 'lucide-react';
import { retrievalApi } from '../services/api';
import { useModelSettings } from '../hooks/useModelSettings';
import { useInputHistory, MAX_INPUT_HISTORY } from '../hooks/useInputHistory';
import ModelSelector from './ModelSelector';
import MarkdownText from './MarkdownText';

interface Message {
    role: 'user' | 'assistant';
    content: string;
    chunks?: any[];
    execution_time?: number;
    strategy?: string;
    has_error?: boolean;
    used_fallback?: boolean;
    pipeline_config?: any;
    streaming?: boolean;   // 답변 생성 중 (스트리밍 자리표시)
    // 실패한 검색 스테이지 — routed_to 가 있으면 실패 연결로 넘어갔고, 없으면 거기서 멈췄다
    stage_failures?: { stage: string; index?: number; kind: 'error' | 'empty'; message?: string; routed_to?: string | null }[];
    // 답변 근거 검사 (Answer Check 카드) — 근거 문맥에 없는 문장
    // 처리 중 응답하지 않은 인프라 — 답변이 있어도 근거가 빠졌을 수 있다
    infra_errors?: { service: string; kind: string; message: string }[];
    answer_check?: { checked?: number; unsupported?: { sentence: string; reason?: string }[]; action?: string; error?: string } | null;
}

interface ChatInterfaceProps {
    kbId: string;
    strategy: string;
    // BM25 Settings
    bm25TopK: number;
    bm25Tokenizer: 'llm' | 'morpho';
    useMultiPOS: boolean;
    // ANN Settings
    annTopK: number;
    annThreshold: number;
    useParallelSearch?: boolean;
    // Reranker
    useReranker: boolean;
    rerankerTopK: number;
    rerankerThreshold: number;
    useLLMReranker: boolean;
    llmChunkStrategy: string;
    // NER
    useNER: boolean;
    // Graph
    enableGraphSearch: boolean;
    graphHops: number;
    // 2-Stage
    bruteForceTopK?: number;
    bruteForceThreshold?: number;
    // Inverse
    enableInverseSearch?: boolean;
    inverseExtractionMode?: 'always' | 'auto';
    // Graph Relation Filter (Neo4j)
    useRelationFilter?: boolean;
    // Schema Mode (for Promoted Ontology)
    useSchemaMode?: boolean;
    // Dynamic Schema (for non-promoted KB)
    useDynamicSchema?: boolean;
    useRawLog?: boolean;
    customQueryPrompt?: string; // Add this
    // Pipeline Configuration
    pipeline?: { stages: any[] };
    onChunksReceived: (chunks: any[], logs?: string[], pipeline?: any) => void;
    graphBackend?: string;
}

export default function ChatInterface({
    kbId,
    strategy,
    bm25TopK,
    bm25Tokenizer,
    useMultiPOS,
    annTopK,
    annThreshold,
    useParallelSearch,
    useReranker,
    rerankerTopK,
    rerankerThreshold,
    useLLMReranker,
    llmChunkStrategy,
    useNER,
    enableGraphSearch,
    graphHops,
    bruteForceTopK,
    bruteForceThreshold,
    enableInverseSearch,
    inverseExtractionMode,
    useRelationFilter,
    useSchemaMode,
    useDynamicSchema,
    useRawLog,
    customQueryPrompt, // Add Destructuring
    pipeline, // Pipeline configuration
    onChunksReceived,
    graphBackend
}: ChatInterfaceProps) {
    const [messages, setMessages] = useState<Message[]>([]);
    const [input, setInput] = useState('');
    const [isLoading, setIsLoading] = useState(false);
    // 보낸 질문 기록 (KB별 최대 100개) — ↑/↓ 로 불러오기, 기록 버튼으로 목록 조회
    const inputHistory = useInputHistory(kbId);
    const [historyPos, setHistoryPos] = useState(-1);   // -1 = 기록을 보고 있지 않음
    const [historyDraft, setHistoryDraft] = useState('');
    const [isHistoryOpen, setIsHistoryOpen] = useState(false);
    const [historyFilter, setHistoryFilter] = useState('');
    const { settings, updateSetting } = useModelSettings();
    const messagesEndRef = useRef<HTMLDivElement>(null);

    const [isChatPromptModalOpen, setIsChatPromptModalOpen] = useState(false);
    const [tempChatPrompt, setTempChatPrompt] = useState('');
    const [isLoadingChatPrompt, setIsLoadingChatPrompt] = useState(false);
    const [chatPromptError, setChatPromptError] = useState('');

    const openChatPromptEditor = () => {
        setIsChatPromptModalOpen(true);
        setTempChatPrompt('');
        setChatPromptError('');
        setIsLoadingChatPrompt(true);
        retrievalApi.getChatPrompt()
            .then(res => setTempChatPrompt(res.data.content ?? ''))
            .catch(e => setChatPromptError(e.response?.data?.detail ?? 'Failed to load prompt'))
            .finally(() => setIsLoadingChatPrompt(false));
    };

    const saveChatPrompt = async () => {
        setIsLoadingChatPrompt(true);
        setChatPromptError('');
        try {
            await retrievalApi.updateChatPrompt(tempChatPrompt);
            setIsChatPromptModalOpen(false);
        } catch (e: any) {
            setChatPromptError(e.response?.data?.detail ?? 'Failed to save prompt');
        } finally {
            setIsLoadingChatPrompt(false);
        }
    };

    const scrollToBottom = () => {
        messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
    };

    useEffect(() => {
        scrollToBottom();
    }, [messages]);

    const handleSend = async () => {
        if (!input.trim()) return;

        const userMessage: Message = {
            role: 'user',
            content: input
        };

        setMessages(prev => [...prev, userMessage]);
        const queryToSend = input;
        inputHistory.add(queryToSend);
        setHistoryPos(-1);
        setInput('');
        setIsLoading(true);

        // Clear previous search results
        onChunksReceived([]);

        await executeQuery(queryToSend);
    };

    const handleResend = async (query: string) => {
        if (isLoading) return;

        const userMessage: Message = {
            role: 'user',
            content: query
        };

        setMessages(prev => [...prev, userMessage]);
        inputHistory.add(query);
        setIsLoading(true);

        // Clear previous search results
        onChunksReceived([]);

        await executeQuery(query);
    };

    const executeQuery = async (queryText: string) => {

        try {
            // Auto-switch to hybrid strategy when graph search is enabled or implied by strategy
            let effectiveStrategy = strategy;

            if (strategy === 'hybrid_graph' || strategy === 'hybrid_ontology') {
                effectiveStrategy = 'hybrid';
            } else if (enableGraphSearch) {
                effectiveStrategy = 'hybrid';
            } else if (strategy === 'graph') {
                // If graph search is off but strategy is 'graph', use 'ann' instead
                effectiveStrategy = 'ann';
            }

            console.log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━');
            console.log('🚀 [Frontend] Sending Chat Request to Backend');
            console.log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━');

            // Determine top_k based on strategy
            const effectiveTopK = (strategy === 'hybrid' || strategy === 'hybrid_graph' || strategy === 'hybrid_ontology' || strategy === 'ann' || strategy === '2-stage') ? annTopK : bm25TopK;
            const is2Stage = strategy === '2-stage';

            console.log('[Strategy]', {
                original_strategy: strategy,
                effective_strategy: effectiveStrategy,
            });
            console.log('[Graph Settings]', {
                enable_graph_search: enableGraphSearch,
                graph_hops: graphHops,
                graph_backend: 'auto-detected by backend'
            });
            console.log('[Inverse Relation Settings] ⚠️', {
                enable_inverse_search: enableInverseSearch,
                inverse_extraction_mode: inverseExtractionMode,
            });
            console.log('[Other]', {
                top_k: effectiveTopK,
                use_reranker: useReranker,
                custom_query_prompt: customQueryPrompt ? 'SET' : 'NOT SET'
            });
            console.log('━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━');

            const chatBody = {
                query: queryText,
                top_k: effectiveTopK,
                score_threshold: annThreshold,
                strategy: effectiveStrategy,
                use_reranker: useReranker,
                reranker_top_k: rerankerTopK,
                reranker_threshold: rerankerThreshold,
                use_llm_reranker: useLLMReranker,
                llm_chunk_strategy: llmChunkStrategy,
                use_ner: useNER,
                // BM25 Settings
                bm25_top_k: bm25TopK,
                use_llm_keyword_extraction: bm25Tokenizer === 'llm',
                use_multi_pos: useMultiPOS,
                use_parallel_search: useParallelSearch,
                // ANN Settings
                ann_top_k: annTopK,
                ann_threshold: annThreshold,
                // Graph Settings
                enable_graph_search: enableGraphSearch,
                graph_hops: Number(graphHops) || 2,
                // 2-Stage Settings
                use_brute_force: is2Stage,
                brute_force_top_k: bruteForceTopK,
                brute_force_threshold: bruteForceThreshold,
                enable_inverse_search: enableInverseSearch,
                inverse_extraction_mode: inverseExtractionMode,
                use_relation_filter: useRelationFilter,
                use_schema_mode: useSchemaMode,
                use_dynamic_schema: useDynamicSchema,
                use_raw_log: useRawLog,
                custom_query_prompt: customQueryPrompt, // Pass to API
                // Model configurations
                model_config: settings.chat_llm,
                model_config_keyword: settings.keyword_llm,
                // 운영 탭: 운영 구성(config=live)으로 — 외부 에이전트와 같은 결과.
                // 테스트 탭: 편집 중인 구성을 실어 보낸다 (config=draft, 저장 전 변경도 바로 시험).
                config: (pipeline as any)?.mode === 'live' ? 'live' : 'draft',
                caller: 'ui',
                pipeline: (pipeline as any)?.mode === 'live' ? undefined
                    : (pipeline && pipeline.stages.length > 0 ? pipeline : undefined)
            };

            // 스트리밍 우선: 검색 결과를 먼저 보여 주고 답변은 생성되는 대로 표시. 실패하면(시작 전) 일반 요청으로.
            let response: { data: any };
            let streamStarted = false;
            let streamText = '';
            try {
                const final = await retrievalApi.chatStream(kbId, chatBody, {
                    onRetrieval: (d) => {
                        streamStarted = true;
                        onChunksReceived(d.chunks, d.execution_log);
                        setMessages(prev => [...prev, { role: 'assistant', content: '', streaming: true }]);
                    },
                    onToken: (t) => {
                        streamText += t;
                        const text = streamText;
                        setMessages(prev => {
                            const next = [...prev];
                            const last = next[next.length - 1];
                            if (last && last.streaming) next[next.length - 1] = { ...last, content: text };
                            return next;
                        });
                    },
                });
                response = { data: final };
            } catch (streamErr) {
                // 인프라 응답 없음이면 다시 시도해도 같으니 바로 알린다
                if (streamStarted || (streamErr as any)?.infra) throw streamErr;
                console.warn('[ChatInterface] 스트리밍 실패 → 일반 요청', streamErr);
                response = await retrievalApi.chat(kbId, chatBody);
            }
            // 스트리밍 자리표시 메시지는 최종 메시지로 교체
            setMessages(prev => (prev.length && prev[prev.length - 1].streaming ? prev.slice(0, -1) : prev));

            // Debug: Log the raw API response to verify data integrity
            console.log('[ChatInterface] Raw API response chunks:', response.data.chunks);
            if (response.data.chunks && response.data.chunks.length > 0) {
                console.log('[ChatInterface] First chunk metadata:', response.data.chunks[0].metadata);
                console.log('[ChatInterface] First chunk extracted_keywords:', response.data.chunks[0].metadata?.extracted_keywords);
            }

            const assistantMessage: Message = {
                role: 'assistant',
                content: response.data.answer,
                chunks: response.data.chunks,
                execution_time: response.data.execution_time,
                strategy: response.data.strategy,
                has_error: response.data.has_error,
                used_fallback: response.data.used_fallback,
                stage_failures: response.data.stage_failures,
                answer_check: response.data.answer_check,
                infra_errors: response.data.infra_errors,
                pipeline_config: response.data.pipeline_config
            };

            setMessages(prev => [...prev, assistantMessage]);
            if (response.data.chunks) {
                // Pass logs and pipeline config if available
                onChunksReceived(
                    response.data.chunks,
                    response.data.execution_log,
                    response.data.pipeline_config
                );
            }
        } catch (error: any) {
            console.error('Chat error:', error);
            const infraMessage: string | undefined = error?.infra?.message ?? error?.response?.data?.infra?.message;
            setMessages(prev => (prev.length && prev[prev.length - 1].streaming ? prev.slice(0, -1) : prev));
            const errorMessage: Message = {
                role: 'assistant',
                has_error: !!infraMessage,
                content: infraMessage
                    ? `${infraMessage}\n인프라를 확인한 뒤 다시 시도해 주세요.`
                    : 'Sorry, I encountered an error while processing your request.'
            };
            setMessages(prev => [...prev, errorMessage]);
        } finally {
            setIsLoading(false);
        }
    };

    const handleKeyPress = (e: React.KeyboardEvent) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            handleSend();
        }
    };

    // ↑/↓: 커서가 첫 줄(↑)·마지막 줄(↓)에 있을 때만 기록을 넘긴다 — 여러 줄 편집은 방해하지 않음
    const handleHistoryKey = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
        if (e.nativeEvent.isComposing || e.shiftKey || e.altKey || e.metaKey || e.ctrlKey) return;
        if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
        const el = e.currentTarget;
        const items = inputHistory.items;
        if (e.key === 'ArrowUp') {
            if (el.value.slice(0, el.selectionStart).includes('\n')) return;
            if (historyPos + 1 >= items.length) return;
            e.preventDefault();
            if (historyPos === -1) setHistoryDraft(input);
            setHistoryPos(historyPos + 1);
            setInput(items[historyPos + 1]);
        } else {
            if (historyPos === -1 || el.value.slice(el.selectionEnd).includes('\n')) return;
            e.preventDefault();
            const next = historyPos - 1;
            setHistoryPos(next);
            setInput(next === -1 ? historyDraft : items[next]);
        }
    };

    const pickHistory = (q: string) => {
        setInput(q);
        setHistoryPos(-1);
        setIsHistoryOpen(false);
        setHistoryFilter('');
    };
    const filteredHistory = historyFilter.trim()
        ? inputHistory.items.filter(q => q.toLowerCase().includes(historyFilter.trim().toLowerCase()))
        : inputHistory.items;

    return (
        <>
        <div className="card" style={{
            height: '100%',
            display: 'flex',
            flexDirection: 'column',
            border: '1px solid var(--border)',
            borderRadius: '12px'
        }}>
            <div style={{
                display: 'flex',
                alignItems: 'center',
                gap: '0.5rem',
                padding: '5px 8px',
                borderBottom: '1px solid var(--border)',
                flexWrap: 'wrap',
            }}>
                <h3 style={{ margin: 0, flexShrink: 0 }}>Chat with Knowledge Base</h3>
                <ModelSelector
                    type="llm"
                    value={settings.chat_llm}
                    onChange={(cfg) => updateSetting('chat_llm', cfg)}
                    onEditPrompt={openChatPromptEditor}
                />
            </div>

            <div style={{
                flex: 1,
                overflowY: 'auto',
                padding: '1rem',
                background: '#f9fafb'
            }}>
                {messages.length === 0 && (
                    <div style={{
                        textAlign: 'center',
                        color: 'var(--text-secondary)',
                        padding: '2rem',
                        fontSize: '0.9rem',
                        marginTop: '20%'
                    }}>
                        <div style={{ marginBottom: '1rem', fontSize: '2rem' }}>💬</div>
                        Start a conversation by asking a question about your documents.
                    </div>
                )}

                {messages.map((msg, idx) => (
                    <div
                        key={idx}
                        style={{
                            marginBottom: '1rem',
                            display: 'flex',
                            justifyContent: msg.role === 'user' ? 'flex-end' : 'flex-start'
                        }}
                    >
                        <div
                            style={{
                                maxWidth: '85%',
                                padding: '0.75rem 1rem',
                                borderRadius: '12px',
                                background: msg.role === 'user'
                                    ? 'var(--primary)'
                                    : (msg.has_error || msg.used_fallback)
                                        ? 'rgba(255, 99, 71, 0.1)'  // Light tomato for error/fallback
                                        : 'white',
                                color: msg.role === 'user' ? 'white' : 'var(--text-primary)',
                                boxShadow: '0 1px 2px rgba(0,0,0,0.05)',
                                border: msg.role === 'assistant'
                                    ? (msg.has_error || msg.used_fallback)
                                        ? '1px solid rgba(255, 99, 71, 0.4)'  // Tomato border for error/fallback
                                        : '1px solid var(--border)'
                                    : 'none',
                                display: 'flex',
                                flexDirection: 'column',
                                gap: '0.25rem'
                            }}
                        >
                            <div style={{ display: 'flex', alignItems: 'flex-start', gap: '0.5rem', justifyContent: 'space-between' }}>
                                <div style={{ flex: 1, minWidth: 0, whiteSpace: msg.role === 'assistant' ? 'normal' : 'pre-wrap', wordBreak: 'break-word' }}>
                                    {msg.role === 'assistant' ? <MarkdownText text={msg.content} /> : msg.content}
                                    {msg.streaming && <span style={{ opacity: 0.5 }}>{msg.content ? ' ▍' : '답변 작성 중…'}</span>}
                                    {msg.role === 'assistant' && msg.answer_check && (
                                        <div style={{ marginTop: '0.4rem', fontSize: '0.75rem', color: msg.answer_check.unsupported?.length || msg.answer_check.error ? '#b45309' : '#15803d' }}>
                                            {msg.answer_check.error
                                                ? `답변 검사 실패: ${msg.answer_check.error.slice(0, 120)}`
                                                : msg.answer_check.unsupported?.length
                                                    ? <>
                                                        <div>답변 검사: {msg.answer_check.checked}문장 중 근거 없음 {msg.answer_check.unsupported.length}개{msg.answer_check.action === 'remove' ? ' (답변에서 뺌)' : ''}</div>
                                                        {msg.answer_check.unsupported.map((u, i) => (
                                                            <div key={i} title={u.reason} style={{ paddingLeft: '0.6rem' }}>✗ {u.sentence.slice(0, 140)}{u.reason ? ` — ${u.reason.slice(0, 80)}` : ''}</div>
                                                        ))}
                                                    </>
                                                    : `답변 검사: ${msg.answer_check.checked ?? 0}문장 모두 근거 있음`}
                                        </div>
                                    )}
                                    {msg.role === 'assistant' && !!msg.infra_errors?.length && (
                                        <div style={{ marginTop: '0.4rem', fontSize: '0.75rem', color: '#b91c1c' }}>
                                            {msg.infra_errors.map((f, i) => <div key={i}>⚠ {f.message} 답변의 근거가 빠졌을 수 있습니다.</div>)}
                                        </div>
                                    )}
                                    {msg.role === 'assistant' && !!msg.stage_failures?.length && (
                                        <div style={{ marginTop: '0.4rem', fontSize: '0.75rem', color: '#b91c1c' }}>
                                            {msg.stage_failures.map((f, i) => (
                                                <div key={i}>
                                                    ⚠ {f.stage}{f.index ? ` (Stage ${f.index})` : ''} {f.kind === 'error' ? '오류' : '결과 없음'}
                                                    {f.routed_to ? ` → 실패 연결로 ${f.routed_to}` : ' → 파이프라인 중단'}
                                                    {f.kind === 'error' && f.message ? `: ${f.message.slice(0, 160)}` : ''}
                                                </div>
                                            ))}
                                        </div>
                                    )}
                                </div>
                                {msg.role === 'user' && (
                                    <button
                                        onClick={() => handleResend(msg.content)}
                                        disabled={isLoading}
                                        title="Resend this question"
                                        style={{
                                            background: 'rgba(255, 255, 255, 0.1)',
                                            border: 'none',
                                            cursor: isLoading ? 'not-allowed' : 'pointer',
                                            padding: '4px',
                                            borderRadius: '4px',
                                            opacity: isLoading ? 0.5 : 0.8,
                                            display: 'flex',
                                            alignItems: 'center',
                                            marginTop: '2px',
                                            transition: 'opacity 0.2s',
                                            flexShrink: 0
                                        }}
                                        onMouseEnter={(e) => { if (!isLoading) e.currentTarget.style.opacity = '1'; }}
                                        onMouseLeave={(e) => { e.currentTarget.style.opacity = isLoading ? '0.5' : '0.8'; }}
                                    >
                                        <RotateCcw size={12} color="white" />
                                    </button>
                                )}
                            </div>


                            {msg.role === 'assistant' && (msg.execution_time !== undefined || msg.strategy) && (
                                <div style={{
                                    marginTop: '0.5rem',
                                    paddingTop: '0.5rem',
                                    borderTop: '1px solid #eee',
                                    fontSize: '0.7rem',
                                    color: '#9ca3af',
                                    display: 'flex',
                                    gap: '1rem',
                                    alignItems: 'center'
                                }}>
                                    {msg.execution_time !== undefined && (
                                        <span title="Execution Time">⏱️ {msg.execution_time.toFixed(2)}s</span>
                                    )}
                                    {msg.strategy && (
                                        <span title="Search Strategy">⚙️ {msg.strategy}</span>
                                    )}
                                </div>
                            )}
                        </div>
                    </div>
                ))}

                {isLoading && !(messages.length && messages[messages.length - 1].streaming) && (
                    <div style={{ display: 'flex', justifyContent: 'flex-start', marginBottom: '1rem' }}>
                        <div style={{
                            padding: '0.75rem 1rem',
                            borderRadius: '12px',
                            background: 'white',
                            border: '1px solid var(--border)',
                            display: 'flex',
                            alignItems: 'center',
                            gap: '0.5rem'
                        }}>
                            <Loader2 size={16} className="spin" />
                            <span style={{ fontSize: '0.875rem', color: 'var(--text-secondary)' }}>
                                Thinking...
                            </span>
                        </div>
                    </div>
                )}

                <div ref={messagesEndRef} />
            </div>

            <div style={{ padding: '1rem', borderTop: '1px solid var(--border)', background: 'white', borderBottomLeftRadius: '12px', borderBottomRightRadius: '12px' }}>
                {isHistoryOpen && (
                    <div style={{ marginBottom: '0.5rem', border: '1px solid var(--border)', borderRadius: '8px', background: 'white', boxShadow: '0 4px 12px rgba(0,0,0,0.08)' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', padding: '0.5rem 0.6rem', borderBottom: '1px solid var(--border)' }}>
                            <span style={{ fontSize: '0.8rem', fontWeight: 600, whiteSpace: 'nowrap' }}>
                                질문 기록 {inputHistory.items.length}/{MAX_INPUT_HISTORY}
                            </span>
                            <input
                                className="input"
                                value={historyFilter}
                                onChange={(e) => setHistoryFilter(e.target.value)}
                                placeholder="검색"
                                autoFocus
                                onKeyDown={(e) => { if (e.key === 'Escape') setIsHistoryOpen(false); }}
                                style={{ flex: 1, padding: '0.3rem 0.5rem', fontSize: '0.8rem', minWidth: 0 }}
                            />
                            {inputHistory.items.length > 0 && (
                                <button className="btn" style={{ fontSize: '0.75rem', padding: '0.2rem 0.5rem' }}
                                    onClick={() => { if (window.confirm('이 KB의 질문 기록을 모두 지울까요?')) inputHistory.clear(); }}>
                                    전체 삭제
                                </button>
                            )}
                            <button className="btn" title="닫기" style={{ padding: '0.2rem 0.35rem' }} onClick={() => setIsHistoryOpen(false)}>
                                <X size={14} />
                            </button>
                        </div>
                        <div style={{ maxHeight: '220px', overflowY: 'auto' }}>
                            {filteredHistory.length === 0 ? (
                                <div style={{ padding: '0.75rem', fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
                                    {inputHistory.items.length === 0 ? '아직 보낸 질문이 없습니다.' : '검색 결과가 없습니다.'}
                                </div>
                            ) : filteredHistory.map(q => (
                                <div key={q} className="chat-history-item"
                                    style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', padding: '0.4rem 0.6rem', cursor: 'pointer', fontSize: '0.85rem' }}
                                    title={q}
                                    onClick={() => pickHistory(q)}>
                                    <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{q}</span>
                                    <button className="btn" title="이 기록 삭제" style={{ padding: '0.1rem 0.25rem', flexShrink: 0 }}
                                        onClick={(e) => { e.stopPropagation(); inputHistory.remove(q); }}>
                                        <X size={12} />
                                    </button>
                                </div>
                            ))}
                        </div>
                    </div>
                )}
                <div style={{ display: 'flex', gap: '0.5rem' }}>
                    <button
                        className="btn"
                        onClick={() => setIsHistoryOpen(o => !o)}
                        title={`질문 기록 (최대 ${MAX_INPUT_HISTORY}개) — 입력창에서 ↑/↓ 로도 불러올 수 있습니다`}
                        style={{ alignSelf: 'flex-end', height: '45px', padding: '0 0.75rem', flexShrink: 0 }}
                    >
                        <History size={18} />
                    </button>
                    <textarea
                        className="input"
                        value={input}
                        onChange={(e) => { setInput(e.target.value); setHistoryPos(-1); }}
                        onKeyPress={handleKeyPress}
                        onKeyDown={handleHistoryKey}
                        placeholder="Ask a question..."
                        rows={1}
                        style={{
                            flex: 1,
                            resize: 'none',
                            padding: '0.75rem',
                            minHeight: '45px',
                            maxHeight: '150px'
                        }}
                        disabled={isLoading}
                    />
                    <button
                        className="btn btn-primary"
                        onClick={handleSend}
                        disabled={isLoading || !input.trim()}
                        style={{
                            alignSelf: 'flex-end',
                            height: '45px',
                            padding: '0 1.5rem'
                        }}
                    >
                        {isLoading ? <Loader2 size={18} className="spin" /> : <Send size={18} />}
                        Send
                    </button>
                </div>
            </div>
        </div>

        {isChatPromptModalOpen && createPortal(
            <div style={{
                position: 'fixed',
                top: 0, left: 0, right: 0, bottom: 0,
                backgroundColor: 'rgba(0, 0, 0, 0.5)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                zIndex: 10000
            }}>
                <div style={{
                    backgroundColor: 'white',
                    borderRadius: '12px',
                    padding: '1.5rem',
                    width: '700px',
                    maxHeight: '80vh',
                    display: 'flex',
                    flexDirection: 'column',
                    boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.1)'
                }}>
                    <h3 style={{ marginTop: 0, marginBottom: '0.4rem', fontSize: '1.1rem', fontWeight: 600 }}>
                        Chat Answer Generation Prompt
                    </h3>
                    <p style={{ fontSize: '0.8rem', color: '#64748b', marginBottom: '0.75rem' }}>
                        System prompt used by the LLM to generate answers from retrieved context. The user message will include Context and Question.
                    </p>
                    {chatPromptError && (
                        <div style={{ color: '#ef4444', fontSize: '0.85rem', marginBottom: '0.5rem' }}>
                            {chatPromptError}
                        </div>
                    )}
                    <textarea
                        value={tempChatPrompt}
                        onChange={(e) => setTempChatPrompt(e.target.value)}
                        style={{
                            flex: 1,
                            minHeight: '400px',
                            width: '100%',
                            background: '#1e293b',
                            color: '#e2e8f0',
                            padding: '1.25rem',
                            borderRadius: '8px',
                            fontFamily: "'JetBrains Mono', 'Fira Code', monospace",
                            fontSize: '0.9rem',
                            border: '1px solid #334155',
                            resize: 'none',
                            outline: 'none',
                            lineHeight: '1.6'
                        }}
                        spellCheck={false}
                        disabled={isLoadingChatPrompt}
                        placeholder="Enter system prompt..."
                    />
                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.75rem', marginTop: '1rem' }}>
                        <button
                            onClick={() => setIsChatPromptModalOpen(false)}
                            style={{
                                padding: '0.5rem 1rem',
                                backgroundColor: '#f1f5f9',
                                border: '1px solid #e2e8f0',
                                borderRadius: '6px',
                                cursor: 'pointer',
                                fontSize: '0.9rem'
                            }}
                        >
                            Cancel
                        </button>
                        <button
                            onClick={saveChatPrompt}
                            disabled={isLoadingChatPrompt}
                            style={{
                                padding: '0.5rem 1rem',
                                backgroundColor: '#3b82f6',
                                color: 'white',
                                border: 'none',
                                borderRadius: '6px',
                                cursor: isLoadingChatPrompt ? 'not-allowed' : 'pointer',
                                fontSize: '0.9rem'
                            }}
                        >
                            {isLoadingChatPrompt ? 'Saving...' : 'Save Changes'}
                        </button>
                    </div>
                </div>
            </div>,
            document.body
        )}
        </>
    );
}
