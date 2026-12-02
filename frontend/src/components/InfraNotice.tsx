import { useEffect, useState } from 'react';

// 인프라(Mongo·Milvus·Fuseki·Neo4j) 응답 없음 알림. 감시하지 않고, 요청이 실패했을 때만 뜬다.
export default function InfraNotice() {
    const [message, setMessage] = useState<string | null>(null);

    useEffect(() => {
        const onInfra = (e: Event) => setMessage((e as CustomEvent<string>).detail);
        window.addEventListener('ragaas:infra', onInfra);
        return () => window.removeEventListener('ragaas:infra', onInfra);
    }, []);

    if (!message) return null;
    return (
        <div role="alert" style={{
            position: 'sticky', top: 0, zIndex: 1000, display: 'flex', justifyContent: 'space-between', gap: '1rem',
            padding: '0.6rem 1rem', background: '#fef2f2', color: '#b91c1c', borderBottom: '1px solid #fecaca',
        }}>
            <span>⚠ {message} 인프라를 확인한 뒤 새로 고침해 주세요.</span>
            <button onClick={() => setMessage(null)} aria-label="알림 닫기"
                style={{ background: 'none', border: 'none', color: 'inherit', cursor: 'pointer' }}>✕</button>
        </div>
    );
}
