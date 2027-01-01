// Putting things on the page.
//
// Agents and suppliers write the reasons, carts and names shown here, and this origin is the one
// an operator signs in to. They used to be pasted into markup. A string given to these functions
// can only ever become text: there is no way to say "this one is markup", so nobody can say it
// by mistake.

/** An element, its attributes, its listeners (`onclick: act`) and what is inside it. */
export function el(tag, about = {}, ...inside) {
  const element = document.createElement(tag)
  for (const [name, value] of Object.entries(about)) {
    if (name.startsWith('on')) element.addEventListener(name.slice(2), value)
    else if (value === true) element.setAttribute(name, '')
    else if (value !== false && value != null) element.setAttribute(name, readable(value))
  }
  return fill(element, ...inside)
}

/** Take out what is in an element and put this there. */
export function fill(element, ...inside) {
  element.replaceChildren(...inside.flat(Infinity)
    .filter((one) => one != null && one !== false && one !== '')
    .map((one) => (one instanceof Node ? one : document.createTextNode(readable(one)))))
  return element
}

/** A listener that does `act`, and not again before that is over.
 *
 * Meanwhile the button is marked as off and not disabled. A browser takes the keyboard away from a
 * button that is disabled, and whoever pressed it would be left nowhere.
 */
export const once = (button, act) => async (event) => {
  event.preventDefault()
  if (button.hasAttribute('aria-disabled')) return
  button.setAttribute('aria-disabled', 'true')
  try {
    await act()
  } finally {
    button.removeAttribute('aria-disabled')
  }
}

/** A row of buttons of which one is on. `chosen` is given its value. */
export function oneOf(group, chosen) {
  const buttons = [...group.querySelectorAll('button')]
  for (const button of buttons) {
    button.addEventListener('click', () => {
      for (const other of buttons) other.setAttribute('aria-pressed', other === button)
      chosen(button.value)
    })
  }
}

// Control characters, direction overrides and everything else that cannot be seen. One of them
// in a payee's name is enough to make it read as another name.
const UNSEEN = new RegExp('(?![\n\t])[\\p{Cc}\\p{Cf}\\p{Co}\\p{Cs}\\p{Zl}\\p{Zp}\\u034f'
  + '\\u115f\\u1160\\u17b4\\u17b5\\u2800\\u3164\\uffa0\\u{e0100}-\\u{e01ef}]', 'gu')

/** Any value as text, with what nobody can see written out. */
export function readable(value) {
  const text = typeof value === 'object' ? (value ? JSON.stringify(value) : '') : String(value)
  return text.replace(UNSEEN, (c) => (
    `[U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}]`))
}

/** A line that is less important than the one before it. */
export const small = (...inside) => el('p', { class: 'small' }, ...inside)

/** A name and what there is to say under it, for a <dl>. */
export const fact = (name, ...inside) => [el('dt', {}, name), el('dd', {}, ...inside)]

/** One element in `list` for each item, in order.
 *
 * The page is drawn again every few seconds. An element whose item did not change is not
 * touched, and one that did keeps what was open and where the keyboard was, so that drawing
 * never takes away what somebody is reading.
 */
export function keyed(list, items, key, draw) {
  const old = new Map([...list.children].map((child) => [child.drawnFor, child]))
  items.forEach((item, place) => {
    const id = key(item), from = JSON.stringify(item)
    let child = old.get(id)
    old.delete(id)
    if (child?.drawnFrom !== from) {
      child = Object.assign(redraw(child, draw(item)), { drawnFor: id, drawnFrom: from })
    }
    if (list.children[place] !== child) list.insertBefore(child, list.children[place] ?? null)
  })
  for (const gone of old.values()) gone.remove()
}

function redraw(before, after) {
  if (!before) return after
  const held = before.contains(document.activeElement)
  const open = [...before.querySelectorAll('details')].map((d) => d.open)
  before.replaceWith(after)
  after.querySelectorAll('details').forEach((d, i) => { d.open = open[i] ?? false })
  if (held) after.querySelector('summary, button')?.focus()
  return after
}
