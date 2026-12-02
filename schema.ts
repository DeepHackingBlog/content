// Campos del frontmatter de cada colección (posts, authors, pages).
// Un campo con .optional() o .default(...) es opcional; el resto son obligatorios.
//
// Frontmatter fields for each collection (posts, authors, pages).
// A field with .optional() or .default(...) is optional; the rest are required.
import { z } from 'astro/zod'
import { CATEGORY_IDS } from './categories'
import { LANG_VALUES } from '@i18n/languages'

const LANG_ENUM = z.enum(LANG_VALUES)

export const postSchema = z.object({
  id: z.string(),
  title: z.string(),
  author: z.string(),
  publishedDate: z.date(),
  updatedDate: z.date().optional(),
  image: z.url().optional(),
  description: z.string().optional(),
  categories: z.array(z.enum(CATEGORY_IDS as [string, ...string[]])).min(1),
  draft: z.boolean().default(false),
  featured: z.boolean().default(false),
  lang: LANG_ENUM.default('es'),
})

export const authorSchema = z.object({
  name: z.string(),
  bio: z.string().optional(),
  avatar: z.url().optional(),
  website: z.url().optional(),
  github: z.url().optional(),
  twitter: z.url().optional(),
  linkedin: z.url().optional(),
  lang: LANG_ENUM.default('es'),
})

export const pageSchema = z.object({
  lang: LANG_ENUM.optional(),
})
