import { wsBase } from '../platform/config';
import { getToken } from '../platform/auth';

/** KB 실시간 알림 연결. 브라우저는 WebSocket 에 헤더를 붙일 수 없어 첫 메시지로 토큰을 보낸다 (주소에 넣으면 기록에 남음). */
export function openKbSocket(kbId: string): WebSocket {
    const ws = new WebSocket(`${wsBase()}/ws/${kbId}`);
    ws.addEventListener('open', () => {
        const token = getToken();
        if (token) ws.send(JSON.stringify({ type: 'auth', token }));
    });
    return ws;
}
