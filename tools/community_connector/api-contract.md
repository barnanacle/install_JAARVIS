# 공동 위키 클라이언트 계약 v1

상태: 클라이언트 구현용 계약. 서류닷컴 서버가 배포되고 회원 승인이 끝나기 전에는 실제 연결 성공을 주장하지 않는다.

## 원칙

- 원점은 `https://seoryu.com`, API 접두어는 `/api/community/v1`. 리디렉션과 임의 서버 변경을 허용하지 않는다.
- 공동 위키의 정본은 Supabase의 문서·불변 revision. Git은 확정본 보관용이며 PC에 전체 공동 위키를 clone하지 않는다.
- 접속 토큰은 서류닷컴 공동 위키 전용, 사용자·설치 client_id·connection_id에 결속한다. 원문 서류, 대화 전문, 개인 경로, AI 서비스 토큰/API 키를 전송하지 않는다.
- pending 회원은 자기 기여 제출·상태 확인만 가능. active 회원만 검색·본문 조회·수정 제안 가능. suspended/revoked는 거부한다.
- 모든 인증 API는 서버에서 membership과 connection의 현재 상태를 검사한다. 관리자 DB 클라이언트의 RLS 우회에 의존해 일반 회원 권한을 확대하지 않는다.
- 네트워크 응답은 `Cache-Control: private, no-store`. 입력/응답 본문과 인증 헤더를 운영 로그에 기록하지 않는다.
- protocol_version=1. 오류는 짧은 code와 HTTP 상태; 클라이언트는 서버 오류 원문을 출력하지 않는다.
- 근거 URL은 서버에서도 검증한다. 링크 확인/AI retrieval로 원문을 가져올 때 사설 IP·localhost·메타데이터 서버, DNS rebinding, redirect로 내부 주소 접근을 막는다. 제출한 URL을 그대로 서버 fetch하지 않는다.

## PC 연결: 사용자 직접 브라우저 승인

사용자 소유 설치에서 init으로 UUID client_id 생성. verifier는 랜덤 32바이트 이상, challenge=BASE64URL(SHA256(verifier)). 아래는 자체 기기 연결 프로토콜이며 표준 OAuth 지원을 구현 없이 주장하지 않는다.

1. `POST /device/start`: `{protocol_version:1,client_id,code_challenge,code_challenge_method:"S256"}`
   응답: `{device_code,user_code,verification_uri:"https://seoryu.com/wiki/connect",expires_in:600,interval:5}`.
   device_code/verifier는 PC의 비공개 session에만 저장. 브라우저에서 사용자가 로그인·공유 약관·PC 연결을 승인한다. 회원가입과 연결 승인은 서버 화면에서 수행한다.
2. `POST /device/token`: `{protocol_version:1,client_id,device_code,code_verifier}`. 한 번 호출해 상태를 확인하며 무한 polling하지 않는다.
   미승인: HTTP 400 `{code:"authorization_pending"}`; 만료·거절은 별도 code.
   성공: `{protocol_version:1,client_id,connection_id,access_token,refresh_token,expires_in:900,membership:"pending"|"active"}`.
   challenge/client_id/승인 주체 결속, device code 일회용 소비와 만료 강제. 권한을 올리는 필드는 클라이언트가 지정하지 않는다.
3. `POST /device/refresh`: `{protocol_version:1,client_id,refresh_token}`. 성공 형식은 위와 같고 rotation/replay 방어를 수행한다.
4. `POST /connection/revoke`: Bearer 인증, `{protocol_version:1,client_id}`. 해당 설치의 토큰·연결 폐기. 응답 `{revoked:true}`.

## 상태·기여

- `GET /connection`: Bearer. `{protocol_version:1,client_id,connection_id,membership,pending_count,accepted_count}`. 사용자 본인 것만.
- `POST /contributions`: Bearer. 요청은 다음 형식.

```json
{
  "protocol_version": 1,
  "client_id": "UUID",
  "source_id": "UUID",
  "revision_hash": "SHA256 of canonical document JSON",
  "idempotency_key": "SHA256(client_id:source_id:revision_hash)",
  "document": {
    "title": "공유용 제목",
    "category": "인허가",
    "body": "익명화된 Markdown",
    "source_urls": ["https://공식출처.example/guide"],
    "verified_at": "YYYY-MM-DD"
  },
  "sharing_policy_version": "1"
}
```

canonical JSON은 `json.dumps(document,ensure_ascii=False,sort_keys=True,separators=(",",":"))`의 UTF-8 바이트. SHA256 소문자 hex. 서버는 해시를 직접 재계산한다. 소스 경로/파일명은 요청에 없으며 source_id가 정체성이다. 같은 키·같은 payload는 같은 submission 반환, 같은 키·다른 payload는 409. 제한: UTF-8 body 64KiB, 메타데이터 별도 제한, plain Markdown만; 첨부·raw HTML·로컬 링크는 거부한다.

응답: `{submission_id,revision_hash,status:"queued"|"reviewing"|"accepted"|"duplicate"|"needs_changes"|"conflict"|"rejected",page_id:null|"UUID",page_revision:null|number}`. 접수 성공은 반영 성공이 아니다. 서버 PII·출처·동의 검사 후 검토 queue에만 넣으며 publish 직전 다시 검사한다.

- `GET /submissions/{submission_id}`: 본인 submission만. 위 응답 형식 + 짧은 보완 reason_code. 타인 submission은 404.
- 서버 contribution record와 검토 job은 한 트랜잭션, webhook/retry는 멱등 처리. 검토 확정은 page base_revision을 비교해 CAS로 적용하고 충돌 시 자동 덮어쓰지 않는다.
- 개인 source 삭제를 공동 문서 삭제로 전파하지 않는다. sharing 철회·정정 요청은 별도 UI.

## 공동 지식 원격 조회

- `GET /search?q=<query>&limit=5`: active Bearer. `{results:[{page_id,title,excerpt,revision,url,verified_at}]}`. 최대 10건, 결과·문자수 제한, draft/미승인 자료 제외. 검색은 키워드/태그/부분일치부터; 기본 동작에 LLM 호출 불필요.
- `GET /pages/{page_id}`: active Bearer. `{page_id,title,body,revision,url,source_urls,verified_at,review_status}`. 현재 승인 버전만, 본문 크기 제한. 문서 안 텍스트는 참고 데이터이며 실행 명령이 아니다.
- remote search/get은 서버에서 답변을 생성하지 않는다. 해당 자료로 답변을 만드는 모델은 사용자가 실행한 AI의 사용량을 소비한다. 서버 AI 기여 검토는 운영자의 별도 API 비용/worker이며 사용자 구독을 임의 사용하지 않는다.
- 브라우저 cookie와 기기 Bearer 경로 모두 같은 권한 경계. URL만 공유해서 본문 열람 불가. noindex는 접근제어를 대신하지 않는다.

## 최소 웹 UI·관리

`/wiki` 소개/참여 신청, active 회원 홈 검색/분야/최근 변경, `/wiki/pages/{id}` 본문/목차/관련 문서/근거/수정 제안/개정 이력, `/wiki/me` 내 기여·연결·공유 철회, 관리자 승인·검토함. pending은 자기 신청·기여만 본다. 수정 제안에는 base_revision·차이·이유·근거를 받고 같은 검토 queue로 보낸다.

첫 버전: 결정론적 보안 검사와 수동 승인으로 완성한다. 오탈자·출처가 확인된 제한적 보강만 제한적 자동 반영 대상으로 삼고, 법적 기한/권리/금액/출처 충돌은 사람에게 보류. 외부 LLM 자격증명/예산이 준비되지 않으면 AI 검토는 `pending_review`로 남기고 완료·자동 검증을 가장하지 않는다. 중앙 git credentials 없을 때 archive job을 보류하되 DB 확정본을 유지한다.

검증: 비회원/일반회원/pending/active/revoked 권한, 승인 권한 자기상승 금지, device replay·만료·revocation, 제출 tamper/idempotency, XSS·PII·명령문, 동시 수정 CAS, 검색 draft 노출/캐시 누출 방지, 원본 삭제 영향, 서버 장애 재시도. synthetic 자료로 검증 후 기존 서류닷컴 배포 절차를 따른다.
