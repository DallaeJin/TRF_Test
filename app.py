import os
import json
import re
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder='static')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCREENS_DIR = os.path.join(BASE_DIR, 'screens')
FLOWS_DIR   = os.path.join(BASE_DIR, 'flows')

sessions = {}


# ── 파일 로드 ──────────────────────────────────────────────────────────

def load_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)

def match_flow(message):
    for fn in sorted(os.listdir(FLOWS_DIR)):
        if not fn.endswith('.json'):
            continue
        try:
            flow = load_json(os.path.join(FLOWS_DIR, fn))
            for kw in flow.get('triggerKeywords', []):
                if kw in message:
                    return flow, fn
        except Exception:
            pass
    return None, None

def load_screen(screen_id):
    if not screen_id:
        return None, None
    fp = os.path.join(SCREENS_DIR, f'{screen_id}.json')
    if os.path.exists(fp):
        return load_json(fp), f'screens/{screen_id}.json'
    return None, None


# ── 템플릿 ────────────────────────────────────────────────────────────

def fmt_amount(val):
    try:
        return f"{int(str(val).replace(',', '')):,}"
    except:
        return str(val)

def fill(template, data):
    def replace(m):
        v = data.get(m.group(1), m.group(0))
        return str(v)
    return re.sub(r'\{(\w+)\}', replace, str(template))


# ── 입력값 추출 패턴 ───────────────────────────────────────────────────

BANK_PAT   = re.compile(r'신한|국민|하나|우리|농협|카카오|토스|기업|씨티|케이뱅크')
ACCT_PAT   = re.compile(r'\d[\d\-]{5,}')
AMOUNT_PAT = re.compile(r'([+\-]?\s*[\d,]+)\s*(만\s*원|만|천\s*원|원)?')
QUICK_AMTS = {'+1만': 10000, '+5만': 50000, '+10만': 100000, '+100만': 1000000}

def extract_fields(message, screen):
    extracted = {}
    s_id = screen.get('screenId', '')

    if s_id == 'N_TR_010101':
        b = BANK_PAT.search(message)
        a = ACCT_PAT.search(message)
        if b: extracted['bank'] = b.group()
        if a: extracted['accountNumber'] = a.group()

    elif s_id == 'N_TR_010102':
        msg = message.strip()
        if msg in QUICK_AMTS:
            extracted['amount'] = QUICK_AMTS[msg]
        elif msg == '전액':
            extracted['amount'] = 3200000  # mock 이체가능금액
        else:
            m = AMOUNT_PAT.search(msg)
            if m:
                num_str = m.group(1).replace(' ', '').replace(',', '').lstrip('+')
                try:
                    num = int(num_str)
                    unit = (m.group(2) or '').replace(' ', '')
                    if '만' in unit:
                        num *= 10000
                    elif '천' in unit:
                        num *= 1000
                    extracted['amount'] = num
                except ValueError:
                    pass

    return extracted


# ── 진행 키워드 ────────────────────────────────────────────────────────

ADVANCE_KW = {'다음', '확인', '진행', '맞아', '네', '예', 'ㅇㅇ', '맞습니다', '진행해', '이체할게', '이체해줘', '보낼게', '이체'}
CANCEL_KW  = {'취소', '그만', '중단', '처음으로', '그만할게'}

def is_advance(msg):
    return any(kw in msg for kw in ADVANCE_KW)

def is_cancel(msg):
    return any(kw in msg for kw in CANCEL_KW)


# ── 화면별 응답 생성 ───────────────────────────────────────────────────

MOCK = {
    'recipientName':     '김신한',
    'fromBank':          '신한',
    'fromAccountNumber': '110-541-888111',
    'availableAmount':   '3,200,000',
    'toBank':            '신한',
    'toAccountNumber':   '110-541-888293',
    'amount':            '300,000',
    'txId':              'TX202406250001',
    'completedAt':       '2026-06-25 10:30:22',
    'feeAmount':         '0',
    'feePayerType':      '본인 부담',
    'feeDiscountReason': '동행 계좌 우대',
    'accountHolder':     '김신한',
    'currentLimit':      '2,000,000',
    'requestedAmount':   '0',
}

# 모의 한도 설정 (실제 API 연동 시 서버에서 조회)
MOCK_LIMITS = {
    'availableAmount': 3_200_000,   # 이체가능금액 (잔액)
    'oneTimeLimit':    2_000_000,   # 1회 이체 한도
    'dailyLimit':     10_000_000,   # 1일 이체 한도
}

def make_data(collected):
    d = dict(MOCK)
    d.update(collected)
    for key in ('amount', 'requestedAmount', 'currentLimit'):
        if key in d:
            d[key] = fmt_amount(d[key])
    return d


# ── 검증 엔진 ──────────────────────────────────────────────────────────

def validate_amount(amount):
    """
    Returns ('ok', None) | ('error', msg) | ('redirect', screen_id)
    screen JSON의 validations + nextStepId.conditions를 반영:
      - amount > availableAmount  → inline error (잔액 부족)
      - amount > oneTimeLimit     → redirect N_TR_100102_P01 (1회 한도 초과)
    """
    if amount < 1:
        return 'error', '이체금액은 1원 이상이어야 합니다.'
    avail = MOCK_LIMITS['availableAmount']
    if amount > avail:
        return 'error', f'이체가능금액({fmt_amount(avail)}원)을 초과했습니다. 금액을 다시 입력해주세요.'
    limit = MOCK_LIMITS['oneTimeLimit']
    if amount > limit:
        return 'redirect', 'N_TR_100102_P01'
    return 'ok', None


def respond_010101(screen, step_state, extracted, collected):
    msgs   = screen.get('agentMessages', {})
    data   = make_data(collected)
    recent = screen.get('mockData', {}).get('recentTransfers', [])

    if step_state == 'awaiting_input':
        rows = '\n'.join(
            f"| {r['name']} | {r['bank']} | `{r['accountNumber']}` |"
            for r in recent
        )
        table = f"\n\n**최근이체 목록**\n| 이름 | 은행 | 계좌번호 |\n|------|------|----------|\n{rows}"
        chips = [f"{r['bank']} {r['accountNumber']}" for r in recent]
        return fill(msgs.get('welcome', ''), data) + table, ['agentMessages', 'mockData', 'tabs'], chips

    elif step_state == 'confirming':
        bank = collected.get('bank', data['toBank'])
        acct = collected.get('accountNumber', data['toAccountNumber'])
        return (
            f"**{bank}은행 {acct}** 계좌를 확인했습니다.\n\n"
            f"| 항목 | 내용 |\n|------|------|\n"
            f"| 은행 | {bank} |\n"
            f"| 계좌번호 | {acct} |\n"
            f"| 예금주 | {data['accountHolder']} |\n\n"
            f"다음 단계로 이동하시겠습니까?",
            ['agentMessages', 'inputFields', 'mockData'],
            ['다음', '취소'],
        )

    return '', [], []


def respond_010102(screen, step_state, extracted, collected):
    msgs  = screen.get('agentMessages', {})
    data  = make_data(collected)
    quick = [b['label'] for b in screen.get('quickButtons', [])]

    if step_state == 'awaiting_input':
        return (
            fill(msgs.get('guide', ''), data),
            ['agentMessages', 'displayInfo', 'quickButtons'],
            quick,
        )
    elif step_state == 'confirming':
        amt = fmt_amount(collected.get('amount', 0))
        return (
            f"**{amt}원**을 입력하셨습니다.\n\n"
            f"- 출금계좌: {data['fromBank']} {data['fromAccountNumber']}\n"
            f"- 이체가능금액: {data['availableAmount']}원\n\n"
            f"이 금액으로 다음 단계로 이동하시겠습니까?",
            ['agentMessages', 'inputFields', 'validations'],
            ['확인', '취소'],
        )

    return '', [], []


def respond_010103(screen, collected):
    msgs = screen.get('agentMessages', {})
    data = make_data(collected)
    return fill(msgs.get('confirm', ''), data), ['agentMessages', 'displayInfo', 'actions'], ['이체', '취소']


def respond_010104_success(screen, collected):
    msgs = screen.get('agentMessages', {})
    data = make_data(collected)
    return fill(msgs.get('success', ''), data), ['agentMessages', 'displayInfo'], []


def respond_010104_fail(screen, collected):
    msgs = screen.get('agentMessages', {})
    data = make_data({**collected, 'errorMessage': '일시적인 오류가 발생했습니다.'})
    return fill(msgs.get('fail', ''), data), ['agentMessages', 'displayInfo'], ['다시 시도']


def respond_100102_P01(screen, collected):
    msgs = screen.get('agentMessages', {})
    data = make_data(collected)
    return (
        fill(msgs.get('limitExceeded', ''), data),
        ['agentMessages', 'displayInfo'],
        ['한도 변경 (미구현)', '취소'],
    )


def build_response(screen, step_state, extracted, collected):
    s_id = screen.get('screenId', '')

    if s_id == 'N_TR_010101':
        return respond_010101(screen, step_state, extracted, collected)
    if s_id == 'N_TR_010102':
        return respond_010102(screen, step_state, extracted, collected)
    if s_id == 'N_TR_010103':
        return respond_010103(screen, collected)
    if s_id == 'N_TR_010104_success':
        return respond_010104_success(screen, collected)
    if s_id == 'N_TR_010104_fail':
        return respond_010104_fail(screen, collected)
    if s_id == 'N_TR_100102_P01':
        return respond_100102_P01(screen, collected)

    msgs = screen.get('agentMessages', {})
    data = make_data(collected)
    for key in ('welcome', 'guide', 'confirm', 'success', 'scheduled', 'limitExceeded'):
        if key in msgs:
            return fill(msgs[key], data), ['agentMessages', 'title'], []

    return f'**{screen.get("title", "")}** 화면입니다.', ['title'], []


# ── 단계 전환 판단 ─────────────────────────────────────────────────────

def decide_next(screen, step_state, extracted, collected, user_msg, session):
    """
    반환값: (next_screen_id or None, new_step_state, validation_error or None)
    None → 현재 화면 유지
    validation_error 가 있으면 response에 에러 메시지를 prepend
    """
    s_id = screen.get('screenId', '')
    adv  = is_advance(user_msg)
    next_default = (screen.get('nextStepId') or {}).get('default')

    if s_id == 'N_TR_010101':
        if step_state == 'awaiting_input' and ('bank' in extracted or 'accountNumber' in extracted):
            return None, 'confirming', None
        if step_state == 'confirming' and adv:
            return next_default, 'awaiting_input', None

    elif s_id == 'N_TR_010102':
        if step_state == 'awaiting_input' and 'amount' in extracted:
            result, detail = validate_amount(extracted['amount'])
            if result == 'error':
                # 잔액 부족 등 인라인 오류 → 화면 유지, 에러 메시지 표시
                del collected['amount']  # 잘못된 금액 제거
                return None, 'awaiting_input', detail
            elif result == 'redirect':
                # 1회 한도 초과 → N_TR_100102_P01로 라우팅
                limit = MOCK_LIMITS['oneTimeLimit']
                collected['currentLimit']    = limit
                collected['requestedAmount'] = extracted['amount']
                return detail, 'awaiting_input', None  # detail = screen_id
            else:
                return None, 'confirming', None
        if step_state == 'confirming' and adv:
            return next_default, 'awaiting_input', None

    elif s_id == 'N_TR_010103':
        if adv:
            return next_default, 'awaiting_input', None

    return None, step_state, None  # 현재 유지


# ── API ───────────────────────────────────────────────────────────────

@app.route('/')
def root():
    return send_from_directory('static', 'index.html')


@app.route('/api/chat', methods=['POST'])
def chat():
    body     = request.get_json(silent=True) or {}
    sid      = body.get('sessionId', 'default')
    user_msg = body.get('message', '').strip()

    if not user_msg:
        return jsonify({'error': '메시지를 입력하세요.'}), 400

    session = sessions.get(sid, {
        'currentFlow':    None,
        'currentFlowFile': None,
        'currentStep':    None,
        'stepState':      'awaiting_input',
        'collectedData':  {},
        'allLoadedFiles': [],
    })

    turn_loaded = []

    # 취소 처리
    if is_cancel(user_msg) and session['currentFlow']:
        sessions.pop(sid, None)
        return jsonify({
            'response': '이체를 취소했습니다. 다시 시작하려면 **\"이체하고 싶어\"** 라고 말씀해주세요.',
            'debug': {'turnLoaded': [], 'currentFlow': None, 'currentStep': None,
                      'accessedFields': [], 'extractedData': {}, 'collectedData': {},
                      'allLoadedFiles': [], 'currentScreenJson': None},
        })

    # 1. 플로우 매칭
    just_started = False
    if not session['currentFlow']:
        flow, flow_fn = match_flow(user_msg)
        if not flow:
            return jsonify({
                'response': (
                    "안녕하세요! SOL-Biz 챗봇입니다.\n\n"
                    "지원 업무:\n- **이체** — \"이체하고 싶어\", \"송금하고 싶어\""
                ),
                'debug': {'turnLoaded': [], 'currentFlow': None, 'currentStep': None,
                          'accessedFields': [], 'extractedData': {}, 'collectedData': {},
                          'allLoadedFiles': [], 'currentScreenJson': None},
            })
        session['currentFlow']     = flow
        session['currentFlowFile'] = f'flows/{flow_fn}'
        session['currentStep']     = flow.get('entryScreenId')
        session['stepState']       = 'awaiting_input'
        just_started = True
        matched_kw = next((kw for kw in flow.get('triggerKeywords', []) if kw in user_msg), '')
        entry = {
            'file':    f'flows/{flow_fn}',
            'type':    'flow',
            'reason':  '트리거 키워드 매칭',
            'detail':  f'키워드 "{matched_kw}" → {flow["flowName"]}',
            'preview': {
                'flowId': flow['flowId'], 'flowName': flow['flowName'],
                'entryScreenId': flow['entryScreenId'],
                'triggerKeywords': flow['triggerKeywords'],
                'steps': flow.get('steps', []),
            },
        }
        turn_loaded.append(entry)
        session['allLoadedFiles'].append(entry)

    # 2. 현재 화면 로드
    screen_data, screen_fn = load_screen(session['currentStep'])
    if not screen_data:
        return jsonify({'error': f'화면을 찾을 수 없습니다: {session["currentStep"]}'}), 500

    screen_entry = {
        'file':    screen_fn,
        'type':    'screen',
        'reason':  '현재 단계 화면 로드',
        'detail':  f'{screen_data.get("screenName", "")} ({session["currentStep"]})',
        'preview': screen_data,
    }
    turn_loaded.append(screen_entry)
    if not any(f['file'] == screen_fn for f in session['allLoadedFiles']):
        session['allLoadedFiles'].append(screen_entry)

    # 3. 입력값 추출 (플로우 시작 첫 메시지는 추출 생략)
    extracted = {} if just_started else extract_fields(user_msg, screen_data)
    session['collectedData'].update(extracted)

    # 4. 다음 단계 전환 판단 (검증 포함)
    next_screen_json = None
    next_id, new_state, val_error = decide_next(
        screen_data, session['stepState'], extracted,
        session['collectedData'], user_msg, session
    )
    session['stepState'] = new_state

    if next_id:
        prev_step = session['currentStep']
        session['currentStep'] = next_id
        nd, nfn = load_screen(next_id)
        if nd:
            next_entry = {
                'file':    nfn,
                'type':    'screen',
                'reason':  '단계 전환',
                'detail':  f'{prev_step} → {next_id} ({nd.get("screenName", "")})',
                'preview': nd,
            }
            turn_loaded.append(next_entry)
            if not any(f['file'] == nfn for f in session['allLoadedFiles']):
                session['allLoadedFiles'].append(next_entry)
            next_screen_json = nd
            response_text, accessed, quick_actions = build_response(nd, 'awaiting_input', {}, session['collectedData'])
        else:
            response_text, accessed, quick_actions = build_response(screen_data, session['stepState'], extracted, session['collectedData'])
    else:
        response_text, accessed, quick_actions = build_response(screen_data, session['stepState'], extracted, session['collectedData'])
        if val_error:
            response_text = f'⚠️ **{val_error}**\n\n' + response_text
            quick_actions = []  # 에러 시 퀵 액션 숨김

    sessions[sid] = session

    return jsonify({
        'response':     response_text,
        'quickActions': quick_actions,
        'debug': {
            'turnLoaded':      turn_loaded,
            'currentFlow':     session['currentFlow']['flowName'] if session['currentFlow'] else None,
            'currentStep':     session['currentStep'],
            'stepState':       session['stepState'],
            'accessedFields':  accessed,
            'extractedData':   extracted,
            'collectedData':   session['collectedData'],
            'allLoadedFiles':  [
                {'file': f['file'], 'reason': f['reason'], 'detail': f.get('detail', '')}
                for f in session['allLoadedFiles']
            ],
            'currentScreenJson': next_screen_json or screen_data,
        },
    })


@app.route('/api/reset', methods=['POST'])
def reset():
    body = request.get_json(silent=True) or {}
    sessions.pop(body.get('sessionId', 'default'), None)
    return jsonify({'status': 'ok'})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5001))
    print(f'\n  SOL-Biz 챗봇 테스트 → http://localhost:{port}\n')
    app.run(debug=True, port=port)
