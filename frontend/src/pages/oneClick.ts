import { useEffect, useState } from "react";

import type { SimulatorPosition } from "../api";
import { formatDate } from "../format";

// What a click on B or S in the option chain does. A button that is lit is a position:
// a second click takes it off again, and a click on the other side switches it.

export type NewLeg = Pick<SimulatorPosition, "expiry" | "strike" | "kind" | "side" | "lots">;
type Leg = NewLeg & { id: string };

/** What a click changed, so that it can be taken back whatever was changed after it. */
export interface Undo<T> {
  text: string;
  before: [index: number, leg: T][];
  added: string[];
}

const sameContract = (one: NewLeg, two: NewLeg) =>
  one.expiry === two.expiry && one.strike === two.strike && one.kind === two.kind;

const nameOf = (leg: NewLeg) =>
  `${leg.strike} ${leg.kind} ${formatDate(leg.expiry).replace(/ \d{4}$/, "")}`;
const lotsOf = (lots: number) => `${lots} ${lots === 1 ? "lot" : "lots"}`;
const did = (leg: NewLeg) => (leg.side === "buy" ? "Bought" : "Sold");

export function click<T extends Leg>(
  all: T[],
  leg: NewLeg,
  {
    isHeld,
    leave,
    enter,
  }: {
    isHeld: (leg: T) => boolean;
    leave: (leg: T) => T | null; // null: as if it had never been there
    enter: (leg: NewLeg) => T;
  },
): { legs: T[]; undo: Undo<T> } {
  const out = all.flatMap((item, index): [number, T][] =>
    isHeld(item) && sameContract(item, leg) ? [[index, item]] : [],
  );
  const leaving = new Set(out.map(([, item]) => item.id));
  const cancels = out.some(([, item]) => item.side === leg.side);
  const kept = all.flatMap((item) => {
    if (!leaving.has(item.id)) return [item];
    const left = leave(item);
    return left ? [left] : [];
  });
  const fresh = cancels ? [] : [enter(leg)];
  const closed = out.some(([, item]) => leave(item) !== null);
  const lots = out.reduce((sum, [, item]) => sum + item.lots, 0);
  const text = cancels
    ? closed
      ? `Closed ${lotsOf(lots)} of ${nameOf(leg)} at the price of now. The result stays in the list.`
      : `Cancelled ${lotsOf(lots)} of ${nameOf(leg)}.`
    : out.length > 0
      ? `Switched ${nameOf(leg)}. ${did(leg)} ${lotsOf(leg.lots)} instead.`
      : `${did(leg)} ${lotsOf(leg.lots)} of ${nameOf(leg)}.`;
  return {
    legs: [...kept, ...fresh],
    undo: { text, before: out, added: fresh.map((item) => item.id) },
  };
}

/** Move a position to another strike.
 *
 * One that was opened at this very moment is only corrected. Anything older is rolled, as at a
 * broker: it is closed at the price of now, and the new strike is opened. Its result so far
 * stays, because a new strike cannot undo what was made or lost.
 */
export function moveStrike<T extends Leg>(
  all: T[],
  id: string,
  strike: number,
  {
    isNew,
    leave,
    enter,
  }: { isNew: (leg: T) => boolean; leave: (leg: T) => T; enter: (leg: T) => T },
): { legs: T[]; undo: Undo<T> } | null {
  const index = all.findIndex((item) => item.id === id);
  const old = all[index];
  if (!old || old.strike === strike) return null;
  const next = { ...old, strike };
  const fresh = isNew(old) ? [] : [enter(next)];
  const here = fresh.length > 0 ? [leave(old), ...fresh] : [next];
  return {
    legs: [...all.slice(0, index), ...here, ...all.slice(index + 1)],
    undo: {
      text:
        fresh.length > 0
          ? `Rolled ${nameOf(old)} to ${strike}. The old one was closed at the price of now.`
          : `Changed ${nameOf(old)} to ${strike}.`,
      before: [[index, old]],
      added: fresh.map((item) => item.id),
    },
  };
}

export function takeBack<T extends Leg>(all: T[], undo: Undo<T>): T[] {
  const back = all.filter((item) => !undo.added.includes(item.id));
  for (const [index, leg] of undo.before) {
    const now = back.findIndex((item) => item.id === leg.id);
    if (now >= 0) back[now] = leg;
    else back.splice(index, 0, leg);
  }
  return back;
}

const SHOWN_FOR = 10_000;

/** The last click, for as long as it is offered to take it back. */
export function useUndo<T>() {
  const [undo, setUndo] = useState<Undo<T> | null>(null);
  useEffect(() => {
    if (!undo) return;
    const timer = setTimeout(() => setUndo(null), SHOWN_FOR);
    return () => clearTimeout(timer);
  }, [undo]);
  return [undo, setUndo] as const;
}
