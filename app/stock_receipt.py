"""Admin-only stock receipt wizard using the existing signed Woo bridge."""
import asyncio
import base64
import io
import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from app import main as m, operations as ops

LABEL = '📦 شارژ موجودی'
FLOW = 'stock_receipt'
LOCKS = {}
TTL = 900


def quantity(value, allow_zero=False):
    value = str(value).translate(m.DIGITS).strip()
    if not re.fullmatch(r'[0-9]{1,5}', value):
        raise ValueError('تعداد را به صورت عدد صحیح مثبت وارد کنید.')
    n = int(value)
    if not (0 if allow_zero else 1) <= n <= 10000:
        raise ValueError('تعداد خارج از بازه مجاز است (حداکثر ۱۰۰۰۰).')
    return n


def price(value):
    raw = str(value).translate(m.DIGITS).strip()
    # Accept grouped thousands, not decimal or ambiguous punctuation.
    if re.fullmatch(r'[0-9]{1,3}(?:[,٬][0-9]{3})+', raw):
        raw = raw.replace(',', '').replace('٬', '')
    if not re.fullmatch(r'[1-9][0-9]{0,11}', raw):
        raise ValueError('قیمت را به صورت عدد صحیح مثبت وارد کنید.')
    return raw


def currency(p):
    return {'IRT': 'تومان', 'IRR': 'ریال', 'IRHT': 'هزار تومان', 'IRHR': 'هزار ریال'}.get(
        p.get('currency'), p.get('currency') or 'واحد سایت')


def fmt_price(value, p):
    if value is None or value == '':
        return 'ثبت نشده'
    try:
        from decimal import Decimal
        n = Decimal(str(value))
        shown = f'{n:,.0f}' if n == n.to_integral_value() else str(n)
        return shown + ' ' + currency(p)
    except Exception:
        return str(value) + ' ' + currency(p)


def stock_summary(d):
    p = d['selected']
    mode = d.get('stock_mode', 'increase')
    n = d['amount']
    if mode == 'none':
        return 'موجودی بدون تغییر'
    current = p['quantity']
    target = current + n if mode == 'increase' else current - n if mode == 'decrease' else n
    label = {'increase': 'افزایش', 'decrease': 'کاهش', 'set': 'تعیین موجودی دقیق'}[mode]
    return f'{label}: {n} عدد\nموجودی پس از ثبت: {target}'


async def management_choices(chat, uid, d):
    p = d['selected']
    session(uid, 'management', d)
    token = d['token']
    rows = []
    if p.get('receivable'):
        rows.extend([[('➕ افزایش موجودی', f'stock:increase:{token}'), ('➖ کاهش موجودی', f'stock:decrease:{token}')],
                     [('🔢 تعیین موجودی دقیق', f'stock:set:{token}')]])
    if p.get('price_enabled') and p.get('price_version'):
        rows.append([('✏️ فقط تغییر قیمت', f'stock:priceonly:{token}')])
    if p.get('parent_id'):
        rows.append([('🏷️ قیمت همه مدل‌ها', f"stock:group:{token}:{p['parent_id']}")])
        rows.append([('↩️ انتخاب مدل دیگر', f"stock:models:{token}:{p['parent_id']}")])
    rows.append([('جست‌وجوی کالای دیگر', f'stock:reset:{token}')])
    note = '' if p.get('receivable') else '\nموجودی این مدل مستقل مدیریت نمی‌شود؛ تغییر قیمت همچنان ممکن است.'
    await chat.send_message(describe(p) + note + '\nچه چیزی را تغییر می‌دهید؟', reply_markup=keyboard(rows))


async def confirm(chat, uid, d):
    p = d['selected']
    session(uid, 'confirm', d)
    change = 'قیمت بدون تغییر'
    if d.get('price_mode'):
        label = 'قیمت اصلی' if d['price_mode'] == 'regular' else 'قیمت تخفیف'
        change = ('حذف تخفیف؛ قیمت اصلی بدون تغییر' if d['price_mode'] == 'sale' and d['new_price'] == ''
                  else label + ' جدید: ' + fmt_price(d['new_price'], p))
    rows = [[('✅ تأیید نهایی', f"stock:apply:{d['token']}")]]
    if p.get('price_enabled') and p.get('price_version'):
        rows.append([('✏️ تغییر قیمت', f"stock:editprice:{d['token']}")])
    rows.append([('لغو و جست‌وجوی جدید', f"stock:reset:{d['token']}")])
    await chat.send_message(
        describe(p) + '\n' + stock_summary(d) + f'\n{change}\n'
        'اطلاعات را بررسی و تأیید کنید.',
        reply_markup=keyboard(rows))


async def price_choices(chat, uid, d):
    p = d['selected']
    session(uid, 'price_choice', d)
    rows = [[('✏️ تغییر قیمت اصلی', f"stock:regular:{d['token']}"),
             ('✏️ تغییر قیمت تخفیف', f"stock:sale:{d['token']}")]]
    if p.get('sale_price') not in ('', None):
        rows.append([('❌ حذف تخفیف', f"stock:clearsale:{d['token']}")])
    if d.get('stock_mode') != 'none':
        rows.append([('بدون تغییر قیمت', f"stock:keepprice:{d['token']}")])
    await chat.send_message('قیمت را هم تغییر می‌دهید؟\n' + describe(p),
                            reply_markup=keyboard(rows))


def keyboard(rows):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(title, callback_data=action) for title, action in row]
        for row in rows
    ])


def session(uid, step, data):
    data['expires'] = time.time() + TTL
    ops.set_state(uid, FLOW, step, data)


def live_state(uid, chat):
    state = ops.get_state(uid)
    if not state or state['flow'] != FLOW:
        return None
    d = state['data']
    if d.get('chat') != chat or d.get('expires', 0) < time.time():
        return None
    return state


async def call(op, data):
    return await asyncio.to_thread(lambda: ops.WooClient().call(op, data))


async def begin(update):
    uid = update.effective_user.id
    session(uid, 'search', {'chat': update.effective_chat.id})
    return await update.effective_message.reply_text(
        '📦 مدیریت موجودی و قیمت\nبخشی از نام محصول یا کد کالا را بفرستید.\n'
        'محصولات ناموجود نیز در نتایج نمایش داده می‌شوند.',
        reply_markup=ops.cancel_menu())


def describe(p):
    return (
        f"{p['name']}\nکد: {p.get('sku') or 'ندارد'} | شناسه: {p['id']}\n"
        f"مدل: {p.get('attributes') or ('دارای چند مدل' if p.get('type') == 'variable' else 'بدون تنوع')}\n"
        f"موجودی فعلی: {p.get('quantity') if p.get('quantity') is not None else 'نامشخص'}\n"
        + (f"قیمت اصلی: {fmt_price(p.get('regular_price'), p)}\n"
           f"قیمت تخفیف: {fmt_price(p.get('sale_price'), p)}\n"
           f"قیمت فعلی فروش: {fmt_price(p.get('current_price'), p)}" if p.get('price_enabled') else '')
    )[:850]


async def cards(chat, uid, d, response):
    items = response.get('products', [])
    # Keep selections from earlier pages valid within the same browsing session.
    d.setdefault('browse_token', secrets.token_hex(6))
    d.setdefault('items', {}).update({str(p['id']): p for p in items})
    d['token'] = d['browse_token']
    session(uid, 'choose', d)
    if not items:
        return await chat.send_message('محصولی پیدا نشد. نام یا کد دیگری بفرستید.')
    if d.get('parent') and d.get('page') == 1:
        await chat.send_message('برای تغییر قیمت همه کدهای این محصول، گزینه زیر را انتخاب کنید؛ یا یک مدل را جداگانه انتخاب کنید.', reply_markup=keyboard([[('🏷️ قیمت همه مدل‌ها', f"stock:group:{d['token']}:{d['parent']}")]]))
    for p in items:
        k = keyboard([[('مدیریت محصول متغیر' if p['type'] == 'variable' else 'انتخاب این محصول',
                       f"stock:pick:{d['token']}:{p['id']}")]])
        caption = describe(p)
        try:
            photo = await call('stock_photo', {'id': p['id']})
            raw = base64.b64decode(photo.get('image', ''), validate=True)
            if not raw:
                raise ValueError('no image')
            image = io.BytesIO(raw)
            image.name = 'product.jpg'
            await chat.send_photo(photo=image, caption=caption, reply_markup=k)
        except Exception:
            await chat.send_message(caption + '\n⚠️ عکس در دسترس نیست؛ کد و مدل را بررسی کنید.', reply_markup=k)
    if response.get('more'):
        await chat.send_message('نتایج بیشتر:', reply_markup=keyboard([
            [('صفحه بعد', f"stock:next:{d['token']}")]]))


async def search(chat, uid, d, value):
    d.pop('model_token', None)
    d.update(query=value, page=1, parent=0, items={}, browse_token=secrets.token_hex(6))
    await cards(chat, uid, d, await call('stock_search', {'q': value, 'page': 1}))


def group_price_valid(group, mode, value):
    for p in group['items']:
        if mode == 'sale' and (not p.get('regular_price') or float(value) >= float(p['regular_price'])):
            raise ValueError('قیمت تخفیفی باید کمتر از قیمت اصلی همه مدل‌ها باشد.')
        if mode == 'regular' and p.get('sale_price') not in ('', None) and float(value) <= float(p['sale_price']):
            raise ValueError('قیمت اصلی باید بیشتر از قیمت تخفیفی همه مدل‌ها باشد.')


def group_summary(g):
    def values(key):
        raw = {str(p.get(key) or '') for p in g['items']}
        if len(raw) == 1:
            return fmt_price(next(iter(raw)), g)
        nums = sorted(float(v) for v in raw if v)
        if not nums:
            return 'ثبت نشده'
        result = fmt_price(str(nums[0]), g) + (' تا ' + fmt_price(str(nums[-1]), g) if nums[-1] != nums[0] else '')
        return result + (' (بعضی مدل‌ها بدون قیمت)' if '' in raw else '')
    return (f"📦 {g['name']}\nتعداد مدل‌ها: {g['count']}\n"
            f"قیمت اصلی: {values('regular_price')}\nقیمت تخفیفی: {values('sale_price')}")


async def show_group(chat, uid, d, parent):
    g = await call('stock_group_detail', {'id': parent})
    d.pop('model_token', None)
    d.update(group=g, token=secrets.token_hex(6), parent=parent, items={}, browse_token=None)
    d.pop('selected', None)
    session(uid, 'group_choice', d)
    await chat.send_message(group_summary(g) + '\nبرای قیمت مشترک نیازی به انتخاب رنگ نیست.\nبرای موجودی، مدل موردنظر را انتخاب کنید.',
        reply_markup=keyboard([
        [('🏷️ قیمت اصلی همه مدل‌ها', f"stock:greg:{d['token']}")],
        [('🏷️ قیمت تخفیفی همه مدل‌ها', f"stock:gsale:{d['token']}")],
        *([[('❌ حذف تخفیف همه مدل‌ها', f"stock:gclear:{d['token']}")]]
          if any(p.get('sale_price') not in ('', None) for p in g['items']) else []),
        [('📦 مدیریت موجودی / انتخاب مدل', f"stock:models:{d['token']}:{parent}")],
        [('🔎 جست‌وجوی کالای دیگر', f"stock:reset:{d['token']}")]]))


async def show_models(chat, uid, d, parent, page=1):
    # One compact list instead of a stream of similar photos. All active variants
    # come from the same verified parent snapshot, even if there are >5.
    g = await call('stock_group_detail', {'id': parent})
    items = g['items']
    size = 10
    pages = max(1, (len(items)+size-1)//size)
    page = min(max(1, page), pages)
    token = secrets.token_hex(6)
    if d.get('parent') == parent and d.get('model_token'):
        token = d['model_token']
    d.update(parent=parent, group=g, page=page, items={str(p['id']):p for p in items},
             browse_token=token, model_token=token, token=token)
    session(uid, 'choose', d)
    rows=[]
    for p in items[(page-1)*size:page*size]:
        name=p.get('attributes') or p.get('sku') or str(p['id'])
        stock=p.get('quantity')
        qty=str(stock) if stock is not None else 'نامشخص'
        rows.append([(f"{name[:38]} | موجودی: {qty}", f"stock:pick:{token}:{p['id']}")])
    nav=[]
    if page>1: nav.append(('صفحه قبل',f"stock:vpage:{token}:{page-1}"))
    if page<pages: nav.append(('صفحه بعد',f"stock:vpage:{token}:{page+1}"))
    if nav: rows.append(nav)
    rows.append([('🏷️ بازگشت به قیمت همه مدل‌ها',f"stock:group:{token}:{parent}")])
    rows.append([('🔎 جست‌وجوی کالای دیگر',f"stock:reset:{token}")])
    await chat.send_message(f"{g['name']}\nمدل‌ها: {len(items)} | صفحه {page} از {pages}\nبرای تغییر موجودی یا قیمت مستقل، مدل را انتخاب کنید.",reply_markup=keyboard(rows))


async def text(update, ctx):
    uid, chat = update.effective_user.id, update.effective_chat
    value = (update.effective_message.text or '').strip()
    if value == LABEL:
        if chat.type != 'private' or not m.allowed(uid):
            return await update.effective_message.reply_text('این بخش فقط برای ادمین‌ها در گفت‌وگوی خصوصی فعال است.')
        async with LOCKS.setdefault(uid, asyncio.Lock()):
            await begin(update)
        return True
    state = ops.get_state(uid)
    if not state or state['flow'] != FLOW:
        return False
    if chat.type != 'private' or not m.allowed(uid):
        return True
    if value in {'❌ لغو عملیات', '⬅️ منوی اصلی'}:
        async with LOCKS.setdefault(uid, asyncio.Lock()):
            ops.clear_state(uid)
            await chat.send_message('منوی اصلی:', reply_markup=ops.main_menu())
        return True
    async with LOCKS.setdefault(uid, asyncio.Lock()):
        state = live_state(uid, chat.id)
        if not state:
            await begin(update)
            return True
        d = state['data']
        try:
            if state['step'] == 'quantity':
                mode = d.get('stock_mode', 'increase')
                n = quantity(value, allow_zero=mode == 'set')
                previous = d['selected']
                # Re-read the live product rather than using pre-deployment SQLite state.
                p = (await call('stock_detail', {'id': previous['id']}))['product']
                if p['identity'] != previous['identity'] or p['quantity'] != previous['quantity'] or not p.get('receivable'):
                    await chat.send_message('موجودی یا مشخصات کالا تغییر کرده است. دوباره محصول را انتخاب کنید.')
                    await begin(update)
                    return True
                if not p.get('price_enabled') or not p.get('price_version'):
                    await chat.send_message('اطلاعات قیمت از سایت دریافت نشد. ثبت انجام نشد؛ دوباره تلاش کنید.')
                    return True
                if mode == 'decrease' and n > p['quantity']:
                    raise ValueError('تعداد کاهش نمی‌تواند بیشتر از موجودی فعلی باشد.')
                d.update(selected=p, stock_mode=mode, amount=n, request_key=secrets.token_hex(16), token=secrets.token_hex(6))
                d.pop('price_mode', None)
                d.pop('new_price', None)
                await price_choices(chat, uid, d)
            elif state['step'] == 'group_price':
                n = price(value)
                g = d['group']
                group_price_valid(g, d['group_mode'], n)
                d.update(group_value=n, request_key=secrets.token_hex(16), token=secrets.token_hex(6))
                session(uid, 'group_confirm', d)
                label = 'اصلی' if d['group_mode']=='regular' else 'تخفیفی'
                await chat.send_message(f"تأیید قیمت {label} همه {g['count']} مدل\n{g['name']}\nقیمت جدید: {fmt_price(n, g)}\nموجودی بدون تغییر",
                    reply_markup=keyboard([[('✅ تأیید تغییر قیمت همه مدل‌ها', f"stock:gapply:{d['token']}")],
                    [('↩️ انتخاب مدل برای موجودی', f"stock:models:{d['token']}:{g['id']}")]]))
            elif state['step'] in {'group_choice','group_confirm'}:
                await chat.send_message('یکی از دکمه‌های پیام را انتخاب کنید.')
            elif state['step'] == 'price':
                n = price(value)
                p = d['selected']
                if d['price_mode'] == 'regular' and p.get('sale_price') not in ('', None) and float(n) <= float(p['sale_price']):
                    raise ValueError('قیمت اصلی باید بیشتر از قیمت تخفیف فعلی باشد.')
                if d['price_mode'] == 'sale':
                    if not p.get('regular_price'):
                        raise ValueError('ابتدا قیمت اصلی را ثبت کنید.')
                    if float(n) >= float(p['regular_price']):
                        raise ValueError('قیمت تخفیف باید کمتر از قیمت اصلی باشد.')
                d['new_price'] = n
                await confirm(chat, uid, d)
            elif state['step'] == 'management':
                await management_choices(chat, uid, d)
            elif state['step'] == 'price_choice':
                await chat.send_message('یکی از گزینه‌های تغییر یا حفظ قیمت را انتخاب کنید.')
            elif state['step'] == 'checking':
                await chat.send_message('نتیجه ثبت قبلی هنوز نیاز به بررسی دارد. شارژ را تکرار نکنید.')
            elif state['step'] == 'confirm':
                await chat.send_message('برای ثبت، دکمه تأیید را بزنید یا عملیات را لغو کنید.')
            else:
                if not 2 <= len(value) <= 100:
                    raise ValueError('حداقل دو حرف از نام یا کد کالا را وارد کنید.')
                await search(chat, uid, d, value)
        except ValueError as exc:
            await chat.send_message(str(exc))
        except Exception:
            await chat.send_message('ارتباط با موجودی سایت برقرار نشد. هیچ شارژی ثبت نشده است.')
    return True


async def callback(update, ctx):
    q = update.callback_query
    parts = (q.data or '').split(':')
    if parts[0] != 'stock':
        return False
    uid, chat = q.from_user.id, update.effective_chat
    if chat.type != 'private' or not m.allowed(uid):
        await q.answer('دسترسی ندارید', show_alert=True)
        return True
    async with LOCKS.setdefault(uid, asyncio.Lock()):
        state = live_state(uid, chat.id)
        valid = state and len(parts) >= 3 and (parts[2] == state['data'].get('token') or
            (parts[1] == 'pick' and state['step'] in {'choose','management'} and parts[2] == state['data'].get('browse_token')))
        if not valid:
            await q.answer('این انتخاب منقضی شده است؛ دوباره جست‌وجو کنید.', show_alert=True)
            return True
        await q.answer()
        d, action = state['data'], parts[1]
        try:
            if action == 'reset':
                await begin(update)
            elif action == 'next' and state['step'] == 'choose':
                d['page'] += 1
                await cards(chat, uid, d, await call('stock_search', {
                    'q': d['query'], 'parent': d['parent'], 'page': d['page']}))
            elif action == 'vpage' and len(parts)==4 and state['step']=='choose' and d.get('parent'):
                await show_models(chat,uid,d,d['parent'],int(parts[3]))
            elif action == 'models' and len(parts)==4 and state['step'] in {'management','group_choice','group_confirm','choose'}:
                parent=int(parts[3])
                if parent not in {d.get('parent'),d.get('selected',{}).get('parent_id'),d.get('group',{}).get('id')}:
                    return True
                await show_models(chat,uid,d,parent)
            elif action == 'group' and len(parts)==4 and state['step'] in {'choose','management'}:
                parent=int(parts[3])
                if parent not in {d.get('parent'),d.get('selected',{}).get('parent_id')}:
                    return True
                await show_group(chat,uid,d,parent)
            elif action in {'greg','gsale'} and state['step']=='group_choice':
                d['group_mode']='regular' if action=='greg' else 'sale'
                session(uid,'group_price',d)
                await chat.send_message('قیمت یکسان جدید همه مدل‌ها را به '+currency(d['group'])+' وارد کنید.')
            elif action == 'gclear' and state['step'] == 'group_choice':
                g = d['group']
                if not any(p.get('sale_price') not in ('', None) for p in g['items']):
                    return True
                d.update(group_mode='sale', group_value='', request_key=secrets.token_hex(16), token=secrets.token_hex(6))
                session(uid, 'group_confirm', d)
                await chat.send_message(f"حذف تخفیف همه {g['count']} مدل\n{g['name']}\nقیمت اصلی هر مدل و موجودی بدون تغییر می‌ماند.",
                    reply_markup=keyboard([[('✅ تأیید حذف تخفیف همه مدل‌ها', f"stock:gapply:{d['token']}")],
                    [('↩️ انتخاب مدل برای موجودی', f"stock:models:{d['token']}:{g['id']}")],
                    [('لغو و جست‌وجوی جدید', f"stock:reset:{d['token']}")]]))
            elif action=='gapply' and state['step']=='group_confirm':
                g=d['group']
                session(uid,'checking',d)
                try:
                    result=await call('stock_group_price',{'id':g['id'],'version':g['version'],
                        'price_mode':d['group_mode'],'new_price':d['group_value'],'actor':str(uid),'request_key':d['request_key']})
                except Exception:
                    try: result=await call('stock_receipt_status',{'request_key':d['request_key']})
                    except Exception: result={}
                count=len(result.get('applied_ids',[]))
                if result.get('status')=='applied' and count==g['count']:
                    message = (f"✅ تخفیف هر {count} مدل حذف شد. قیمت‌های اصلی بدون تغییر." if d['group_mode'] == 'sale' and d['group_value'] == '' else f"✅ قیمت هر {count} مدل ثبت شد.")
                    await chat.send_message(message + f"\n{g['name']}\nموجودی بدون تغییر.")
                    await show_group(chat,uid,d,g['id'])
                else:
                    await chat.send_message(f"⚠️ ثبت گروهی نیاز به بررسی دارد. {count} مدل تأیید شده از {g['count']}. موجودی تغییر نکرده است.\nشناسه پیگیری: {d['request_key']}")
            elif action == 'pick' and state['step'] in {'choose','management'} and len(parts) == 4:
                selected = d['items'].get(parts[3])
                if not selected:
                    return True
                p = (await call('stock_detail', {'id': selected['id']}))['product']
                if p['type'] == 'variable':
                    await show_group(chat, uid, d, p['id'])
                else:
                    d.update(selected=p, token=secrets.token_hex(6))
                    await management_choices(chat, uid, d)
            elif action in {'increase', 'decrease', 'set', 'priceonly'} and state['step'] == 'management':
                p = (await call('stock_detail', {'id': d['selected']['id']}))['product']
                if p['identity'] != d['selected']['identity']:
                    await chat.send_message('مشخصات کالا تغییر کرده است؛ دوباره جست‌وجو کنید.')
                    return True
                if p.get('management_version') != 2:
                    await chat.send_message('نسخه جدید مدیریت محصول در سایت هنوز در دسترس نیست.')
                    return True
                d.update(selected=p, token=secrets.token_hex(6))
                d.pop('price_mode', None)
                d.pop('new_price', None)
                if action == 'priceonly':
                    if not p.get('price_enabled') or not p.get('price_version'):
                        return True
                    d.update(stock_mode='none', amount=0, request_key=secrets.token_hex(16))
                    await price_choices(chat, uid, d)
                elif p.get('receivable'):
                    d['stock_mode'] = action
                    session(uid, 'quantity', d)
                    question = {'increase': 'چند عدد به موجودی اضافه شود؟',
                                'decrease': 'چند عدد از موجودی کم شود؟',
                                'set': 'موجودی نهایی چند عدد باشد؟ (صفر هم مجاز است)'}[action]
                    await chat.send_message(describe(p) + '\n' + question)
            elif action == 'editprice' and state['step'] == 'confirm':
                p = (await call('stock_detail', {'id': d['selected']['id']}))['product']
                if p['identity'] != d['selected']['identity'] or (d.get('stock_mode') != 'none' and p['quantity'] != d['selected']['quantity']):
                    await chat.send_message('موجودی یا مشخصات کالا تغییر کرده است. دوباره جست‌وجو کنید.')
                    return True
                if not p.get('price_enabled') or not p.get('price_version'):
                    await chat.send_message('اطلاعات قیمت از سایت دریافت نشد.')
                    return True
                d.update(selected=p, token=secrets.token_hex(6))
                await price_choices(chat, uid, d)
            elif action == 'keepprice' and state['step'] == 'price_choice':
                if d.get('stock_mode') == 'none':
                    return True
                d.pop('price_mode', None)
                d.pop('new_price', None)
                await confirm(chat, uid, d)
            elif action == 'clearsale' and state['step'] == 'price_choice':
                if d['selected'].get('sale_price') in ('', None):
                    return True
                d.update(price_mode='sale', new_price='', token=secrets.token_hex(6))
                await confirm(chat, uid, d)
            elif action in {'regular', 'sale'} and state['step'] == 'price_choice':
                p = d['selected']
                if action == 'sale' and not p.get('regular_price'):
                    await chat.send_message('ابتدا قیمت اصلی را ثبت کنید.')
                    return True
                d['price_mode'] = action
                session(uid, 'price', d)
                await chat.send_message('قیمت جدید را به ' + currency(p) + ' وارد کنید (عدد صحیح).')
            elif action == 'apply' and state['step'] == 'confirm':
                p = d['selected']
                payload = {'id': p['id'], 'identity': p['identity'], 'expected': p['quantity'],
                           'amount': d['amount'], 'request_key': d['request_key'], 'actor': str(uid)}
                operation = 'stock_manage'
                payload['stock_mode'] = d.get('stock_mode', 'increase')
                if d.get('price_mode'):
                    payload.update(price_mode=d['price_mode'], new_price=d['new_price'],
                                   price_version=p['price_version'])
                # Consume the UI selection before the write. The same request key remains
                # available for read-only recovery, never for an automatic second write.
                session(uid, 'checking', d)
                try:
                    result = await call(operation, payload)
                except Exception:
                    try:
                        result = await call('stock_receipt_status', {'request_key': d['request_key']})
                    except Exception:
                        result = {}
                if result.get('status') == 'applied':
                    price_result = result.get('price_result')
                    price_line = ''
                    if price_result:
                        label = 'قیمت اصلی' if price_result['mode'] == 'regular' else 'قیمت تخفیف'
                        price_line = ('تخفیف حذف شد؛ قیمت اصلی بدون تغییر.\n' if price_result['mode'] == 'sale' and price_result['value'] == ''
                                      else f"{label} ثبت‌شده: {fmt_price(price_result['value'], p)}\n")
                    await chat.send_message(
                        f"✅ تغییرات ثبت شد.\n{p['name']}\n"
                        + ('موجودی بدون تغییر\n' if d.get('stock_mode') == 'none' else f"موجودی ثبت‌شده: {result['quantity']}\n") + price_line +
                        'برای کالای بعدی نام یا کد آن را بفرستید.')
                    if p.get('parent_id'):
                        await show_models(chat,uid,d,p['parent_id'],d.get('page',1))
                    else:
                        session(uid, 'search', {'chat': chat.id})
                elif result.get('status') in {'price_pending', 'price_unverified'}:
                    await chat.send_message('⚠️ نتیجه تغییر قیمت هنوز تأیید نشده است. موجودی تغییر نکرده.\n' + f"شناسه پیگیری: {d['request_key']}")
                    session(uid, 'checking', d)
                elif result.get('status') in {'stock_applied_price_pending', 'stock_applied_price_unverified'}:
                    await chat.send_message(
                        f"⚠️ موجودی ثبت شد: {result.get('quantity')} عدد.\n"
                        'تغییر قیمت هنوز تأیید نشده؛ شارژ را تکرار نکنید.\n'
                        f"شناسه پیگیری: {d['request_key']}")
                    session(uid, 'checking', d)
                else:
                    await chat.send_message(
                        '⚠️ نتیجه شارژ قطعی نیست یا موجودی تغییر کرده است. '
                        f"شناسه پیگیری: {d['request_key']}\n"
                        'برای جلوگیری از شارژ دوباره ابتدا موجودی و سابقه عملیات را بررسی کنید.')
                    session(uid, 'checking', d)
        except Exception:
            await chat.send_message('عملیات تکمیل نشد. دوباره از منوی شارژ موجودی شروع کنید.')
    return True
