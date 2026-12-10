import { jsonb, pgTable, text, timestamp } from "drizzle-orm/pg-core";

export const goldBotStateTable = pgTable("gold_bot_state", {
  stateKey: text("state_key").primaryKey(),
  payload: jsonb("payload").notNull(),
  updatedAt: timestamp("updated_at", { withTimezone: true })
    .notNull()
    .defaultNow(),
});
