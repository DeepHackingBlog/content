// Configuración con la API antigua de colecciones de Astro (type: 'content').
// Solo la usan las versiones del blog anteriores a la migración al Content Layer,
// que ahora define las colecciones en su propio src/content.config.ts.
// Se eliminará cuando esa migración esté en producción. Los campos están en schema.ts.
import { defineCollection } from 'astro:content'
import { postSchema, authorSchema, pageSchema } from './schema'

const posts = defineCollection({
  type: 'content',
  schema: postSchema,
})

const authors = defineCollection({
  type: 'content',
  schema: authorSchema,
})

const pages = defineCollection({
  type: 'content',
  schema: pageSchema,
})

export const collections = {
  posts,
  authors,
  pages,
}
