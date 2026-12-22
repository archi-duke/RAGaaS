/**
 * useInputHistory — 채팅 입력창에 보낸 질문 기록 (KB별, 이 브라우저의 localStorage).
 *
 * - 최근 것이 앞. 같은 질문을 다시 보내면 맨 앞으로 옮긴다 (중복 저장 안 함)
 * - 최대 MAX_INPUT_HISTORY 개. 넘치면 오래된 것부터 버린다
 * - 저장소를 쓸 수 없는 환경(사생활 보호 창 등)에서는 화면 안에서만 유지
 */
import { useCallback, useEffect, useState } from 'react';

export const MAX_INPUT_HISTORY = 100;

const keyOf = (kbId: string) => `chat-input-history-${kbId}`;

function load(kbId: string): string[] {
    try {
        const raw = localStorage.getItem(keyOf(kbId));
        const parsed = raw ? JSON.parse(raw) : [];
        return Array.isArray(parsed) ? parsed.filter((q): q is string => typeof q === 'string').slice(0, MAX_INPUT_HISTORY) : [];
    } catch {
        return [];
    }
}

function save(kbId: string, items: string[]) {
    try {
        localStorage.setItem(keyOf(kbId), JSON.stringify(items));
    } catch {
        /* 저장소 없음 — 화면 안에서만 유지 */
    }
}

export function useInputHistory(kbId: string) {
    const [items, setItems] = useState<string[]>(() => load(kbId));

    useEffect(() => {
        setItems(load(kbId));
    }, [kbId]);

    const update = useCallback((fn: (prev: string[]) => string[]) => {
        setItems(prev => {
            const next = fn(prev);
            save(kbId, next);
            return next;
        });
    }, [kbId]);

    const add = useCallback((query: string) => {
        const q = query.trim();
        if (!q) return;
        update(prev => [q, ...prev.filter(p => p !== q)].slice(0, MAX_INPUT_HISTORY));
    }, [update]);

    const remove = useCallback((query: string) => {
        update(prev => prev.filter(p => p !== query));
    }, [update]);

    const clear = useCallback(() => update(() => []), [update]);

    return { items, add, remove, clear };
}
